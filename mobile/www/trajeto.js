/* Recibo Táxi — trajeto da corrida pelo GPS do aparelho.
 *
 * Com o Waze ou o Maps na frente, o app grava o caminho feito. Este arquivo
 * tem duas partes:
 *
 *   1. As contas (filtrar, medir, simplificar, cortar as pontas, desenhar, e
 *      o valor pelo taximetro do app): sem tela, sem plugin e sem relogio,
 *      para o teste rodar no Node (mobile/testes/trajeto.mjs).
 *   2. O gravador (criarGravador): liga e desliga o plugin
 *      @capgo/background-geolocation e junta os pontos. O plugin, o
 *      armazenamento e o relogio entram por parametro; no teste, sao falsos.
 *
 * Tudo isto so existe com a flag window.TRAJETO_PROTOTIPO ligada (config.js).
 * Desligada, o app.js nem chama este arquivo. Daqui, o que pode sair do
 * aparelho e so o traco SEM as pontas (`exibido`), e so dentro do recibo,
 * quando o motorista deixa marcado "Mostrar o trajeto no recibo". O traco
 * inteiro e os pontos brutos nunca saem.
 *
 * Um ponto e {lat, lng, t, acc}: graus, graus, milissegundos desde 1970 e a
 * precisao em metros (null quando o aparelho nao diz).
 */
(function (raiz) {
  'use strict';

  const RAIO_DA_TERRA_M = 6371000;
  const rad = (g) => (g * Math.PI) / 180;

  const PADRAO = Object.freeze({
    // Ponto com erro acima disto nao entra: em rua de predio alto o GPS chega
    // a 100 m de erro, e o traco atravessaria quarteiroes.
    precisaoMaxM: 50,
    // Com o carro parado o GPS treme. Somar esse tremor deu de 13% a 50% de km
    // a mais na simulacao de 30/11; com 10 m entre pontos, de 1,5% a 5%.
    distanciaMinM: 10,
    // Acima de 250 km/h entre dois pontos e salto do GPS, nao o carro.
    velocidadeMaxMs: 70,
    // Buraco: o carro andou e o aparelho nao gravou (app fechado pelo sistema,
    // economia de bateria, tunel). Tempo parado no sinal NAO e buraco: sem
    // deslocamento nao chega ponto novo (distanceFilter do plugin).
    buracoSegundos: 30,
    buracoMetros: 200,
    // Douglas-Peucker: 8 m tira as centenas de pontos de uma reta sem mudar o
    // desenho da rua.
    toleranciaM: 8,
    maxPontosNoTraco: 500,
    // Privacidade: o que e exibido perde um trecho sorteado em cada ponta. O
    // embarque e o desembarque costumam ser a casa do passageiro.
    corteMinM: 200,
    corteMaxM: 400,
    // Depois dos cortes, menos que isto nao se mostra: sobraria so um risco.
    sobraMinM: 300,
    // Tetos. 20 mil pontos a 10 m sao 200 km; o log nativo tem o mesmo teto.
    maxPontosBrutos: 20000,
    // Parada de seguranca: corrida esquecida aberta nao grava para sempre.
    limiteHoras: 6,
    // O plugin so entrega ponto novo depois de o aparelho andar isto.
    filtroDoPluginM: 10,
  });

  // ── Contas ───────────────────────────────────────────────────────────────

  // Distancia em metros entre dois pontos (haversine).
  function metros(a, b) {
    const dLat = rad(b.lat - a.lat), dLng = rad(b.lng - a.lng);
    const h = Math.sin(dLat / 2) ** 2
      + Math.cos(rad(a.lat)) * Math.cos(rad(b.lat)) * Math.sin(dLng / 2) ** 2;
    return 2 * RAIO_DA_TERRA_M * Math.asin(Math.min(1, Math.sqrt(h)));
  }

  const numero = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : null);

  // Do objeto do plugin (latitude, longitude, accuracy, time) para o ponto
  // daqui. null para o que nao e posicao: fora da faixa, sem hora, ou o
  // (0, 0) que alguns aparelhos mandam antes do primeiro sinal.
  function normalizar(loc) {
    if (!loc || typeof loc !== 'object') return null;
    const lat = numero(loc.latitude), lng = numero(loc.longitude), t = numero(loc.time);
    if (lat === null || lng === null || t === null) return null;
    if (Math.abs(lat) > 90 || Math.abs(lng) > 180 || (lat === 0 && lng === 0) || t <= 0) return null;
    const acc = numero(loc.accuracy);
    return {
      lat: Math.round(lat * 1e6) / 1e6,
      lng: Math.round(lng * 1e6) / 1e6,
      t: Math.round(t),
      acc: acc === null || acc < 0 ? null : Math.round(acc),
    };
  }

  // Forma curta para guardar: [lat, lng, t, acc].
  const compacto = (p) => [p.lat, p.lng, p.t, p.acc];
  const doCompacto = (a) => (Array.isArray(a) && a.length >= 3
    ? normalizar({ latitude: a[0], longitude: a[1], time: a[2], accuracy: a[3] }) : null);

  // Junta as duas fontes (o log nativo e o que chegou pelo JavaScript), na
  // ordem do tempo. O mesmo instante nas duas e o mesmo ponto: fica um.
  function unir(...listas) {
    const porTempo = new Map();
    for (const lista of listas) {
      for (const p of lista || []) if (p && !porTempo.has(p.t)) porTempo.set(p.t, p);
    }
    return [...porTempo.values()].sort((a, b) => a.t - b.t);
  }

  // Tira o que nao e caminho. Devolve os pontos que ficam e a conta do que
  // saiu, por motivo (vai para o diagnostico).
  function filtrar(pontos, { inicio = -Infinity, fim = Infinity, opcoes = {} } = {}) {
    const o = { ...PADRAO, ...opcoes };
    const descartes = { foraDaJanela: 0, imprecisos: 0, saltos: 0, parados: 0 };
    const ficam = [];
    let saltosSeguidos = 0;
    for (const p of unir(pontos)) {
      // 2 s de folga: o relogio do GPS e o do aparelho nao batem no milissegundo.
      if (p.t < inicio - 2000 || p.t > fim + 2000) { descartes.foraDaJanela++; continue; }
      if (p.acc !== null && p.acc > o.precisaoMaxM) { descartes.imprecisos++; continue; }
      const ultimo = ficam[ficam.length - 1];
      if (!ultimo) { ficam.push(p); continue; }
      const d = metros(ultimo, p);
      const dt = (p.t - ultimo.t) / 1000;
      if (dt > 0 && d / dt > o.velocidadeMaxMs) {
        // Tres saltos seguidos para o mesmo lado: o errado era o ponto de
        // antes, que ficou de ancora. Troca a ancora, senao nada mais entra.
        if (++saltosSeguidos >= 3) { ficam[ficam.length - 1] = p; saltosSeguidos = 0; }
        descartes.saltos++;
        continue;
      }
      saltosSeguidos = 0;
      if (d < o.distanciaMinM) { descartes.parados++; continue; }
      ficam.push(p);
    }
    return { pontos: ficam, descartes };
  }

  // Quanto andou, por quanto tempo, e onde ficou sem gravar.
  function medir(pontos, opcoes = {}) {
    const o = { ...PADRAO, ...opcoes };
    let total = 0, emBuracos = 0, maiorIntervaloS = 0;
    const buracos = [];
    for (let i = 1; i < pontos.length; i++) {
      const d = metros(pontos[i - 1], pontos[i]);
      const dt = (pontos[i].t - pontos[i - 1].t) / 1000;
      total += d;
      if (dt > maiorIntervaloS) maiorIntervaloS = dt;
      if (dt > o.buracoSegundos && d > o.buracoMetros) {
        buracos.push({ de: pontos[i - 1].t, ate: pontos[i].t, segundos: Math.round(dt), metros: Math.round(d) });
        emBuracos += d;
      }
    }
    const precisoes = pontos.map((p) => p.acc).filter((a) => a !== null).sort((a, b) => a - b);
    const soma = precisoes.reduce((s, a) => s + a, 0);
    return {
      metros: total,
      duracaoMs: pontos.length > 1 ? pontos[pontos.length - 1].t - pontos[0].t : 0,
      buracos,
      metrosEmBuracos: emBuracos,
      maiorIntervaloS: Math.round(maiorIntervaloS),
      precisaoMediaM: precisoes.length ? Math.round(soma / precisoes.length) : null,
      precisaoMedianaM: precisoes.length ? precisoes[Math.floor(precisoes.length / 2)] : null,
    };
  }

  // Graus para metros num plano, em volta do meio do traco. Serve para a
  // distancia de um ponto a uma reta e para o desenho; numa corrida de cidade
  // o erro da projecao e de centimetros.
  function projetar(pontos) {
    if (!pontos.length) return [];
    const lat0 = rad(pontos.reduce((s, p) => s + p.lat, 0) / pontos.length);
    const k = Math.cos(lat0);
    return pontos.map((p) => ({ x: RAIO_DA_TERRA_M * rad(p.lng) * k, y: RAIO_DA_TERRA_M * rad(p.lat) }));
  }

  function distanciaAoSegmento(p, a, b) {
    const dx = b.x - a.x, dy = b.y - a.y;
    const tamanho2 = dx * dx + dy * dy;
    if (!tamanho2) return Math.hypot(p.x - a.x, p.y - a.y);
    const t = Math.max(0, Math.min(1, ((p.x - a.x) * dx + (p.y - a.y) * dy) / tamanho2));
    return Math.hypot(p.x - (a.x + t * dx), p.y - (a.y + t * dy));
  }

  // Douglas-Peucker, com pilha em vez de recursao: um traco de 20 mil pontos
  // estouraria a pilha de chamadas do WebView.
  function simplificar(pontos, toleranciaM = PADRAO.toleranciaM) {
    if (pontos.length <= 2) return pontos.slice();
    const xy = projetar(pontos);
    const fica = new Uint8Array(pontos.length);
    fica[0] = fica[pontos.length - 1] = 1;
    const pilha = [[0, pontos.length - 1]];
    while (pilha.length) {
      const [de, ate] = pilha.pop();
      let maior = 0, indice = -1;
      for (let i = de + 1; i < ate; i++) {
        const d = distanciaAoSegmento(xy[i], xy[de], xy[ate]);
        if (d > maior) { maior = d; indice = i; }
      }
      if (indice !== -1 && maior > toleranciaM) {
        fica[indice] = 1;
        pilha.push([de, indice], [indice, ate]);
      }
    }
    return pontos.filter((_, i) => fica[i]);
  }

  // Simplifica ate caber no teto de pontos, afrouxando a tolerancia.
  function simplificarAteCaber(pontos, opcoes = {}) {
    const o = { ...PADRAO, ...opcoes };
    let tolerancia = o.toleranciaM;
    let saida = simplificar(pontos, tolerancia);
    for (let i = 0; i < 12 && saida.length > o.maxPontosNoTraco; i++) {
      tolerancia *= 1.5;
      saida = simplificar(pontos, tolerancia);
    }
    return { pontos: saida, toleranciaM: Math.round(tolerancia * 10) / 10 };
  }

  function comprimento(pontos) {
    let total = 0;
    for (let i = 1; i < pontos.length; i++) total += metros(pontos[i - 1], pontos[i]);
    return total;
  }

  const entre = (a, b, f) => ({
    lat: a.lat + (b.lat - a.lat) * f,
    lng: a.lng + (b.lng - a.lng) * f,
    t: Math.round(a.t + (b.t - a.t) * f),
    acc: null,
  });

  // Anda `distancia` metros a partir do comeco e devolve o resto do caminho,
  // com a ponta nova no lugar exato (interpolada).
  function semOComeco(pontos, distancia) {
    let falta = distancia;
    for (let i = 1; i < pontos.length; i++) {
      const d = metros(pontos[i - 1], pontos[i]);
      if (d >= falta && d > 0) return [entre(pontos[i - 1], pontos[i], falta / d), ...pontos.slice(i)];
      falta -= d;
    }
    return [];
  }

  // Tira `inicioM` do comeco e `fimM` do fim. Lista vazia quando o que sobra e
  // curto demais para mostrar sem denunciar as pontas.
  function cortarPontas(pontos, { inicioM, fimM }, opcoes = {}) {
    const o = { ...PADRAO, ...opcoes };
    if (pontos.length < 2 || comprimento(pontos) - inicioM - fimM < o.sobraMinM) return [];
    const semInicio = semOComeco(pontos, inicioM);
    return semOComeco(semInicio.slice().reverse(), fimM).reverse();
  }

  // Sorteado UMA vez por corrida e guardado com o resultado: se cada desenho
  // sorteasse de novo, juntando varios daria para reconstruir as pontas.
  function sortearCortes(aleatorio = Math.random, opcoes = {}) {
    const o = { ...PADRAO, ...opcoes };
    const um = () => Math.round(o.corteMinM + aleatorio() * (o.corteMaxM - o.corteMinM));
    return { inicioM: um(), fimM: um() };
  }

  // Polyline do Google (precisao 5, ~1 m): o traco vira um texto curto. No
  // prototipo serve para guardar e para medir o tamanho.
  function codificar(pontos) {
    let saida = '', antLat = 0, antLng = 0;
    const um = (v) => {
      let n = v < 0 ? ~(v << 1) : v << 1;
      let s = '';
      while (n >= 0x20) { s += String.fromCharCode((0x20 | (n & 0x1f)) + 63); n >>= 5; }
      return s + String.fromCharCode(n + 63);
    };
    for (const p of pontos) {
      const lat = Math.round(p.lat * 1e5), lng = Math.round(p.lng * 1e5);
      saida += um(lat - antLat) + um(lng - antLng);
      antLat = lat; antLng = lng;
    }
    return saida;
  }

  function decodificar(texto) {
    const pontos = [];
    let i = 0, lat = 0, lng = 0;
    const um = () => {
      let resultado = 0, desloca = 0, b;
      do { b = texto.charCodeAt(i++) - 63; resultado |= (b & 0x1f) << desloca; desloca += 5; } while (b >= 0x20);
      return resultado & 1 ? ~(resultado >> 1) : resultado >> 1;
    };
    while (i < texto.length) {
      lat += um(); lng += um();
      pontos.push({ lat: lat / 1e5, lng: lng / 1e5 });
    }
    return pontos;
  }

  // O traco que veio num recibo (o texto do `codificar`), de volta a pontos.
  // Lista vazia para tudo o que nao for um traco de verdade: o texto vem do
  // banco do aparelho, e vai parar num desenho (tela e PDF).
  function doRecibo(texto) {
    if (typeof texto !== 'string' || texto.length < 4 || texto.length > 8000 || !/^[?-~]+$/.test(texto)) return [];
    const pontos = decodificar(texto);
    const serve = pontos.length >= 2 && pontos.length <= 1000 && pontos.every((p) => (
      Number.isFinite(p.lat) && Number.isFinite(p.lng) && Math.abs(p.lat) <= 90 && Math.abs(p.lng) <= 180));
    return serve ? pontos : [];
  }

  // O traco dentro de um retangulo de `largura` x `altura`, com o norte para
  // cima e a mesma escala nos dois eixos. Devolve o "d" do <path> e onde ficam
  // a saida e a chegada. null sem pelo menos dois pontos.
  function paraSvg(pontos, { largura = 320, altura = 180, margem = 14 } = {}) {
    if (!pontos || pontos.length < 2) return null;
    const xy = projetar(pontos);
    const xs = xy.map((p) => p.x), ys = xy.map((p) => p.y);
    const minX = Math.min(...xs), maxX = Math.max(...xs), minY = Math.min(...ys), maxY = Math.max(...ys);
    const larguraM = Math.max(maxX - minX, 1), alturaM = Math.max(maxY - minY, 1);
    const escala = Math.min((largura - 2 * margem) / larguraM, (altura - 2 * margem) / alturaM);
    const sobraX = (largura - larguraM * escala) / 2, sobraY = (altura - alturaM * escala) / 2;
    const tela = xy.map((p) => [
      Math.round((sobraX + (p.x - minX) * escala) * 10) / 10,
      Math.round((sobraY + (maxY - p.y) * escala) * 10) / 10,   // o y da tela cresce para baixo
    ]);
    return {
      d: tela.map(([x, y], i) => `${i ? 'L' : 'M'}${x} ${y}`).join(' '),
      pontos: tela,
      inicio: tela[0],
      fim: tela[tela.length - 1],
      metrosPorPixel: 1 / escala,
    };
  }

  // A barra de escala do desenho: o maior comprimento "redondo" (100 m, 200 m,
  // 500 m, 1 km...) que cabe em `maxPixels`. null quando nem 10 m cabem.
  function escalaDoDesenho(metrosPorPixel, maxPixels = 70) {
    if (!(metrosPorPixel > 0)) return null;
    let escolhido = null;
    for (const m of [10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000, 100000]) {
      if (m / metrosPorPixel <= maxPixels) escolhido = m;
    }
    if (!escolhido) return null;
    return {
      metros: escolhido,
      pixels: Math.round((escolhido / metrosPorPixel) * 10) / 10,
      texto: escolhido >= 1000 ? `${escolhido / 1000} km` : `${escolhido} m`,
    };
  }

  // ── Taximetro do app ─────────────────────────────────────────────────────
  //
  // A conta de um taximetro, sobre o caminho gravado: a bandeirada, mais cada
  // trecho cobrado OU por distancia (o carro andando) OU por tempo (parado ou
  // devagar). Quem decide e a velocidade de transicao: a velocidade em que uma
  // hora parada rende o mesmo que os km andados nessa hora (hora parada / km).
  //
  // NAO e um taximetro aferido: o GPS do celular erra alguns por cento, e onde
  // o taximetro do carro e obrigatorio quem vale e ele. O app mostra o valor e
  // o motorista confirma.
  //
  // `pontos` sao os ja filtrados (Trajeto.filtrar). Antes do primeiro ponto e
  // depois do ultimo o carro nao saiu do lugar (o aparelho so entrega ponto
  // novo depois de andar): e tempo parado. null sem tarifa de km.
  function taximetro(pontos, { inicio, fim, tarifa, bandeira = 1 } = {}) {
    const t = tarifa || {};
    const porKm = numero(bandeira === 2 ? t.km2 : t.km1);
    if (porKm === null || !(porKm > 0)) return null;
    const porHora = Math.max(0, numero(t.hora) || 0);
    const bandeirada = Math.max(0, numero(t.bandeirada) || 0);
    const transicaoMs = porHora > 0 ? porHora / porKm / 3.6 : 0;
    let metrosAndando = 0, metrosTotal = 0, segundosParado = 0;
    const parado = (ms) => { if (ms > 0) segundosParado += ms / 1000; };
    const lista = pontos || [];
    if (lista.length) {
      if (numero(inicio) !== null) parado(lista[0].t - inicio);
      for (let i = 1; i < lista.length; i++) {
        const d = metros(lista[i - 1], lista[i]);
        const dt = (lista[i].t - lista[i - 1].t) / 1000;
        metrosTotal += d;
        if (dt <= 0 || d / dt >= transicaoMs) metrosAndando += d; else segundosParado += dt;
      }
      if (numero(fim) !== null) parado(fim - lista[lista.length - 1].t);
    } else if (numero(inicio) !== null && numero(fim) !== null) {
      parado(fim - inicio);
    }
    const valorKm = (metrosAndando / 1000) * porKm;
    const valorTempo = (segundosParado / 3600) * porHora;
    return {
      valor: bandeirada + valorKm + valorTempo,
      bandeira: bandeira === 2 ? 2 : 1,
      bandeirada,
      km: metrosTotal / 1000,
      kmCobrado: metrosAndando / 1000,
      valorKm,
      segundosParado: Math.round(segundosParado),
      valorTempo,
      transicaoKmh: Math.round(transicaoMs * 3.6 * 10) / 10,
      pontos: lista.length,
    };
  }

  // Dos pontos brutos ao que o cartao mostra. `cortes` vem de sortearCortes().
  function processar(brutos, { inicio, fim, cortes, opcoes = {} } = {}) {
    const { pontos: filtrados, descartes } = filtrar(brutos, { inicio, fim, opcoes });
    const medida = medir(filtrados, opcoes);
    const { pontos: traco, toleranciaM } = simplificarAteCaber(filtrados, opcoes);
    const exibido = cortes ? cortarPontas(traco, cortes, opcoes) : traco;
    return { filtrados, descartes, medida, traco, exibido, toleranciaM };
  }

  // ── Gravador ─────────────────────────────────────────────────────────────
  //
  // plugin   — o BackgroundGeolocation do Capacitor (ou um falso, no teste).
  // guardar  — {get, set, del}: o Guardado do app.js (localStorage).
  // agora    — () => milissegundos; aleatorio — () => [0, 1).
  //
  // O que fica guardado:
  //   'trajeto'        os pontos que chegaram pelo JavaScript, aos poucos, e o
  //                    estado da gravacao. E a reserva: a fonte principal e o
  //                    log do proprio plugin, gravado pelo codigo nativo, que
  //                    continua com o WebView pausado (ele pausa por volta de
  //                    5 min em segundo plano).
  //   'trajeto_final'  o resultado, depois de encerrar.
  // Os dois levam o inicio da corrida: o que for de outra corrida e ignorado.
  function criarGravador({ plugin, guardar, agora = () => Date.now(), aleatorio = Math.random,
                           textos = {}, opcoes = {}, prazoMs = 4000 } = {}) {
    const o = { ...PADRAO, ...opcoes };
    let estado = null;        // o que esta em 'trajeto'
    let ativa = null;         // inicio da corrida que o plugin esta gravando agora
    let geracao = 0;          // ponto de uma gravacao antiga, entregue atrasado, nao entra
    let semSalvar = 0, salvoEm = 0;
    let aoParar = null;       // quem quer saber da parada de seguranca

    const temPlugin = () => !!(plugin && typeof plugin.start === 'function');
    const pausa = (ms) => new Promise((ok) => setTimeout(ok, ms));
    // Pedido ao plugin que nunca derruba nem trava: erro ou demora viram
    // undefined. Um stop() que nao voltasse deixaria a fila abaixo parada, e o
    // cartao do fim da corrida em "Lendo o trajeto" para sempre.
    const tentar = (fn, prazo = prazoMs) => Promise.race([
      (async () => { try { return await fn(); } catch { return undefined; } })(),
      pausa(prazo).then(() => undefined),
    ]);

    // Uma operacao por vez. Sem a fila, apagar uma corrida e comecar outra em
    // seguida podia cruzar os pedidos: o "limpar o log" da corrida apagada
    // chegava depois do "comecar" da nova e levava os primeiros pontos dela.
    let fila = Promise.resolve();
    const emFila = (fn) => {
      const vez = fila.then(fn, fn);
      fila = vez.catch(() => {});
      return vez;
    };

    const novoEstado = (corrida, extras = {}) => ({
      corrida, pontos: [], erros: [], retomadas: 0, cheio: false,
      precisao: extras.precisao || 'desconhecida', plataforma: extras.plataforma || '', iniciadoEm: agora(),
    });

    function carregar(corrida) {
      if (estado && estado.corrida === corrida) return estado;
      const salvo = guardar.get('trajeto');
      const serve = salvo && salvo.corrida === corrida && Array.isArray(salvo.pontos) && Array.isArray(salvo.erros);
      return serve ? salvo : null;
    }

    function salvar() {
      if (!estado) return;
      guardar.set('trajeto', estado);
      semSalvar = 0; salvoEm = agora();
    }

    function anotarErro(codigo) {
      if (!estado) return;
      const c = String(codigo || 'erro').slice(0, 40);
      if (!estado.erros.includes(c) && estado.erros.length < 10) estado.erros.push(c);
      salvar();
    }

    // A gravacao nem chegou ao plugin (sem permissao, por exemplo): o motivo
    // fica guardado com a corrida e aparece no cartao do fim.
    function anotarFalha(corrida, motivo, extras = {}) {
      estado = carregar(corrida) || novoEstado(corrida, extras);
      anotarErro(motivo);
    }

    function receber(loc, minhaGeracao) {
      if (minhaGeracao !== geracao || !estado || !ativa) return;
      const p = normalizar(loc);
      if (!p) return;
      if (estado.pontos.length < o.maxPontosBrutos) estado.pontos.push(compacto(p));
      else estado.cheio = true;
      // Nao a cada ponto: gravar o texto inteiro no localStorage custa mais
      // quanto maior o traco. A cada 5 pontos ou 10 s; o que se perderia entre
      // um e outro esta no log nativo.
      if (++semSalvar >= 5 || agora() - salvoEm > 10000) salvar();
      // Parada de seguranca. So roda quando chega ponto com o WebView acordado;
      // o app.js confere de novo ao voltar para a frente (conferirLimite).
      conferirLimite();
    }

    const passouDoLimite = (corrida) => agora() - new Date(corrida).getTime() > o.limiteHoras * 3600000;

    function conferirLimite() {
      if (!estado || !ativa || !passouDoLimite(ativa)) return false;
      anotarErro('limite_de_tempo');
      const parou = parar();
      if (aoParar) parou.then(() => aoParar('limite_de_tempo'));
      return true;
    }

    async function pararJa() {
      geracao++;
      const estava = ativa;
      ativa = null;
      if (temPlugin()) await tentar(() => plugin.stop());
      salvar();
      return !!estava;
    }

    async function iniciarJa(corrida, { retomada = false, precisao = 'desconhecida', plataforma = '' } = {}) {
      if (!temPlugin()) return { ok: false, motivo: 'sem_plugin' };
      if (ativa === corrida) return { ok: true, ja: true };
      if (passouDoLimite(corrida)) { anotarFalha(corrida, 'limite_de_tempo', { precisao, plataforma }); return { ok: false, motivo: 'limite_de_tempo' }; }
      const minhaGeracao = ++geracao;
      ativa = null;
      const anterior = retomada ? carregar(corrida) : null;
      estado = anterior || novoEstado(corrida, { precisao, plataforma });
      if (anterior) { estado.retomadas++; estado.precisao = precisao; if (plataforma) estado.plataforma = plataforma; }
      salvar();

      // Um start() por cima de outro e recusado (ALREADY_STARTED), e um
      // start() que falhou deixa o plugin "ocupado" no iPhone. Parar antes
      // deixa os dois casos iguais.
      await tentar(() => plugin.stop());
      // Corrida nova comeca com o log vazio: o que estiver la e de outra.
      if (!anterior && typeof plugin.clearLocationLog === 'function') {
        await tentar(() => plugin.clearLocationLog());
        vivo = null;
      }

      let erroDoInicio = null;
      const aoReceber = (loc, erro) => {
        if (erro) {
          const codigo = (erro && (erro.code || erro.message)) || 'erro';
          if (minhaGeracao === geracao) { erroDoInicio = erroDoInicio || codigo; anotarErro(codigo); }
          return;
        }
        receber(loc, minhaGeracao);
      };
      try {
        const partida = plugin.start({
          // Com backgroundMessage o plugin grava com o app em segundo plano.
          // No Android, e o texto da notificacao do servico.
          backgroundTitle: textos.titulo || 'Recibo Táxi',
          backgroundMessage: textos.mensagem || 'Gravando o trajeto da corrida',
          // ARMADILHA (iPhone): sem isto, e com backgroundMessage, o plugin
          // chama requestAlwaysAuthorization e pede "Sempre" por cima do
          // "Durante o uso". A permissao e pedida pelo @capacitor/geolocation,
          // como o app ja faz, e fica em "Durante o uso".
          requestPermissions: false,
          stale: false,
          distanceFilter: o.filtroDoPluginM,
          // O log nativo: continua com o WebView pausado e resiste ao app ser
          // reaberto. E de onde o traco sai ao encerrar.
          locationLog: true,
          locationLogMaxEntries: o.maxPontosBrutos,
        }, aoReceber);
        // ARMADILHA: no Capacitor, o start() e um metodo "de callback". O que
        // ele devolve resolve assim que o pedido SAI do JavaScript, e nao
        // quando o servico sobe. Esperar so por ele nao garante nada.
        await tentar(() => Promise.resolve(partida));
        // A barreira: outro pedido ao mesmo plugin, que so volta depois de o
        // codigo nativo do start() ter rodado. No Android, os metodos de
        // plugin rodam em fila numa thread so (o startForegroundService ja foi
        // chamado quando este responde); no iPhone, os dois vao para a fila
        // principal, em ordem. Um erro do start() (NOT_AUTHORIZED, por
        // exemplo) chega ao callback antes da resposta dela.
        if (typeof plugin.checkPermissions === 'function') await tentar(() => plugin.checkPermissions());
      } catch (e) {
        erroDoInicio = erroDoInicio || (e && (e.code || e.message)) || 'erro';
      }
      if (minhaGeracao !== geracao) return { ok: false, motivo: 'cancelado' };
      if (erroDoInicio) {
        anotarErro(erroDoInicio);
        await tentar(() => plugin.stop());
        return { ok: false, motivo: String(erroDoInicio) };
      }
      ativa = corrida;
      return { ok: true };
    }

    // Le o log do plugin em paginas, a partir de `depoisDe` (0 = inteiro).
    // null quando nao deu para ler. `aoLer` recebe o id do ultimo registro.
    async function lerLogNativo(depoisDe = 0, aoLer = null) {
      if (!temPlugin() || typeof plugin.getLocationLog !== 'function') return null;
      const pontos = [];
      for (let pagina = 0; pagina < 10; pagina++) {
        const lido = await tentar(() => plugin.getLocationLog({ afterId: depoisDe, limit: 5000 }), prazoMs * 2);
        if (!lido || !Array.isArray(lido.entries)) return pagina ? pontos : null;
        for (const e of lido.entries) { const p = normalizar(e); if (p) pontos.push(p); }
        if (lido.entries.length) depoisDe = lido.entries[lido.entries.length - 1].id;
        if (aoLer) aoLer(depoisDe);
        if (lido.entries.length < 5000) break;
      }
      return pontos;
    }

    // Os pontos desta corrida ATE AGORA, para o valor que corre na tela (o
    // taximetro do app). Nao para nem mexe na gravacao. O log e lido aos
    // poucos: cada chamada so pede ao codigo nativo o que chegou depois da
    // anterior, e o resto vem da memoria. Com o WebView pausado (o Waze na
    // frente) nada disto roda; ao voltar, a primeira chamada traz o que faltou.
    let vivo = null;          // { corrida, pontos, ultimoId }
    async function parcialJa(corrida) {
      if (!vivo || vivo.corrida !== corrida) vivo = { corrida, pontos: [], ultimoId: 0 };
      const meu = vivo;
      const novos = await lerLogNativo(meu.ultimoId, (id) => { meu.ultimoId = id; });
      if (novos && novos.length) meu.pontos = unir(meu.pontos, novos);
      const salvo = carregar(corrida);
      const doJs = salvo ? salvo.pontos.map(doCompacto).filter(Boolean) : [];
      return unir(meu.pontos, doJs);
    }

    async function fecharJa(corrida, { fim = agora(), kmGoogle = null, tarifa = null, bandeira = 1 } = {}) {
      await pararJa();
      // O log e gravado numa fila do codigo nativo; os ultimos pontos podem
      // ainda estar a caminho do arquivo.
      await pausa(150);
      const salvo = carregar(corrida);
      const doJs = salvo ? salvo.pontos.map(doCompacto).filter(Boolean) : [];
      const doLog = await lerLogNativo();
      const inicio = new Date(corrida).getTime();
      const naJanela = (p) => p.t >= inicio - 2000 && p.t <= fim + 2000;
      const brutos = unir(doLog || [], doJs).filter(naJanela);

      const anterior = guardar.get('trajeto_final');
      // Os cortes da primeira vez valem para sempre nesta corrida.
      const cortes = anterior && anterior.corrida === corrida && anterior.cortes
        ? anterior.cortes : sortearCortes(aleatorio, o);
      const r = processar(brutos, { inicio, fim, cortes, opcoes: o });

      const nLog = doLog ? doLog.filter(naJanela).length : 0, nJs = doJs.filter(naJanela).length;
      const mediana = medir(brutos, o).precisaoMedianaM;
      let precisao = salvo ? salvo.precisao : 'desconhecida';
      // No iPhone, com "Localização precisa" desligada, a permissao continua
      // "concedida": o sinal e a precisao de quilometros em todos os pontos.
      if (mediana !== null && mediana > 500) precisao = 'aproximada';
      else if (mediana !== null && precisao === 'desconhecida') precisao = 'precisa';

      const traco = codificar(r.traco), exibido = codificar(r.exibido);
      const ultimo = r.filtrados[r.filtrados.length - 1];
      const conta = tarifa ? taximetro(r.filtrados, { inicio, fim, tarifa, bandeira }) : null;
      const resultado = {
        versao: 2,
        corrida,
        cortes,
        // O traco inteiro fica SO no aparelho, para o diagnostico. O que
        // sai no recibo e o `exibido`, sem as pontas.
        traco,
        exibido,
        // O valor pelo taximetro do app, quando quem fecha passa a tarifa.
        taximetro: conta,
        resumo: {
          plataforma: salvo ? salvo.plataforma : '',
          inicio, fim,
          duracaoS: Math.max(0, Math.round((fim - inicio) / 1000)),
          // Quando o carro andou pela ultima vez: corrida esquecida aberta
          // termina muito depois disto. null sem caminho.
          ultimoMovimento: r.filtrados.length >= 2 && ultimo ? ultimo.t : null,
          km: Math.round(r.medida.metros / 10) / 100,
          kmGoogle: numero(kmGoogle),
          // So numeros, para o diagnostico: comparar com o taximetro do carro.
          taximetro: conta ? {
            valor: Math.round(conta.valor * 100) / 100, bandeira: conta.bandeira,
            kmCobrado: Math.round(conta.kmCobrado * 100) / 100, segundosParado: conta.segundosParado,
            transicaoKmh: conta.transicaoKmh,
          } : null,
          pontos: { log: nLog, js: nJs, unidos: brutos.length, filtrados: r.filtrados.length,
                    traco: r.traco.length, exibidos: r.exibido.length },
          descartes: r.descartes,
          precisaoMediaM: r.medida.precisaoMediaM,
          precisaoMedianaBrutaM: mediana,
          buracos: r.medida.buracos.length,
          maiorBuracoS: r.medida.buracos.reduce((m, b) => Math.max(m, b.segundos), 0),
          kmEmBuracos: Math.round(r.medida.metrosEmBuracos / 10) / 100,
          maiorIntervaloS: r.medida.maiorIntervaloS,
          fonte: nLog && nJs ? 'log_e_js' : nLog ? 'so_log' : nJs ? 'so_js' : 'nenhuma',
          logLido: doLog !== null,
          retomadas: salvo ? salvo.retomadas : 0,
          erros: salvo ? salvo.erros.slice() : ['sem_gravacao'],
          cheio: !!(salvo && salvo.cheio),
          precisao,
          toleranciaM: r.toleranciaM,
          tamanho: { traco: traco.length, exibido: exibido.length },
        },
      };
      guardar.set('trajeto_final', resultado);
      return resultado;
    }

    async function descartarJa() {
      // As chaves saem antes de qualquer espera: se o app fechar no meio, nao
      // sobra traco de corrida apagada.
      estado = null;
      vivo = null;
      guardar.del('trajeto');
      guardar.del('trajeto_final');
      await pararJa();
      if (temPlugin() && typeof plugin.clearLocationLog === 'function') await tentar(() => plugin.clearLocationLog());
    }

    // Liga a gravacao da corrida que comecou em `corrida` (o ISO do inicio).
    // Nunca rejeita: devolve {ok, motivo}. Quem chama so abre o Waze DEPOIS
    // de esta promessa resolver (veja o porque no app.js, em sairGravando).
    //
    // `retomada`: a corrida ja tinha uma gravacao (o app foi fechado no meio,
    // ou o motorista tocou em "Voltar para a corrida"); o que ja foi gravado
    // fica, e o intervalo aparece como buraco.
    const iniciar = (corrida, opcoesDoInicio) => emFila(() => iniciarJa(corrida, opcoesDoInicio));
    const parar = () => emFila(pararJa);
    // Encerra a gravacao e monta o resultado. Os pontos brutos NAO sao
    // apagados aqui: se o motorista tocar em "Voltar para a corrida", a
    // gravacao continua de onde parou. Quem apaga e o descartar().
    const fechar = (corrida, opcoesDoFim) => emFila(() => fecharJa(corrida, opcoesDoFim));
    // Os pontos brutos ate agora, sem parar a gravacao (veja parcialJa).
    const parcial = (corrida) => emFila(() => parcialJa(corrida));
    // A corrida foi apagada (lancada, recusada, ou de outro motorista): para
    // tudo e nao sobra ponto nenhum no aparelho, nem no log do plugin.
    const descartar = () => emFila(descartarJa);

    // O resultado guardado desta corrida, ou null.
    function resultado(corrida) {
      const r = guardar.get('trajeto_final');
      return r && r.corrida === corrida && r.resumo ? r : null;
    }

    return {
      iniciar, parar, fechar, parcial, resultado, descartar, conferirLimite, anotarFalha,
      gravando: () => ativa,
      // Ha gravacao guardada desta corrida (para retomar depois de o app ser reaberto)?
      temGravacao: (corrida) => !!carregar(corrida),
      aoPararSozinho: (fn) => { aoParar = fn; },
    };
  }

  raiz.Trajeto = Object.freeze({
    PADRAO, metros, normalizar, unir, filtrar, medir, simplificar, simplificarAteCaber, comprimento,
    cortarPontas, sortearCortes, codificar, decodificar, doRecibo, paraSvg, escalaDoDesenho, processar, taximetro, criarGravador,
  });
})(typeof window !== 'undefined' ? window : globalThis);
