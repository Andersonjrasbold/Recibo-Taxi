// Testa o trajeto pelo GPS (mobile/www/trajeto.js) no Node, sem navegador e
// sem aparelho: as contas e o gravador, com um plugin falso.
//
//   node mobile/testes/trajeto.mjs      confere tudo; sai com 1 se algo falhar
//
// O trajeto.js e um script de pagina (window.Trajeto), como o caixa.js: roda
// num contexto do vm com um window falso.
//
// O que NAO e testado aqui: o plugin de verdade, o GPS, o servico em primeiro
// plano do Android e o modo de segundo plano do iPhone. Isso e no aparelho.
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const AQUI = path.dirname(fileURLToPath(import.meta.url));
const janela = {};
vm.runInNewContext(fs.readFileSync(path.join(AQUI, '..', 'www', 'trajeto.js'), 'utf8'),
  { window: janela, setTimeout, Promise, Map, Uint8Array, Math, Date, Number, String, Array, Object }, { filename: 'trajeto.js' });
const T = janela.Trajeto;

const linhas = [];
const ok = (nome, cond, extra = '') => linhas.push(`${cond ? 'OK   ' : 'FALHA'} ${nome}${cond ? '' : ' :: ' + extra}`);
const perto = (nome, obtido, esperado, folga) =>
  ok(nome, Math.abs(obtido - esperado) <= folga, `${obtido} (esperado ${esperado} ± ${folga})`);
const espera = (ms) => new Promise((r) => setTimeout(r, ms));

// Numeros "aleatorios" sempre iguais: o teste nao pode depender da sorte.
function semente(n) {
  let s = n >>> 0;
  return () => { s = (Math.imul(s, 1664525) + 1013904223) >>> 0; return s / 4294967296; };
}

// Caminho em linha reta para o norte a partir da Paulista: um ponto a cada
// `passoM` metros e `dtS` segundos.
const LAT0 = -23.5617, LNG0 = -46.656;
const M_POR_GRAU = 111194.93;   // metros por grau de latitude (raio de 6.371 km)
function reta(n, { passoM = 20, dtS = 2, t0 = 1_800_000_000_000, acc = 5, lat = LAT0, lng = LNG0 } = {}) {
  return Array.from({ length: n }, (_, i) => ({ lat: lat + (i * passoM) / M_POR_GRAU, lng, t: t0 + i * dtS * 1000, acc }));
}
const comoPlugin = (p) => ({ latitude: p.lat, longitude: p.lng, time: p.t, accuracy: p.acc, altitude: null, speed: null });

// ── Plugin falso ───────────────────────────────────────────────────────────
// Imita o @capgo/background-geolocation 8.6.5: start() "de callback" que
// devolve na hora o id do pedido (como a ponte nativa do Capacitor), log
// nativo com ids crescentes, recusa do segundo start() (ALREADY_STARTED).
function pluginFalso({ atrasoMs = 5 } = {}) {
  const f = {
    chamadas: [], log: [], proximoId: 1, ligado: false, opcoes: null, callback: null,
    webviewVivo: true, erroNoStart: null, logQuebrado: false, stopTravado: false,
    async stop() { f.chamadas.push('stop'); if (f.stopTravado) await new Promise(() => {}); await espera(atrasoMs); f.ligado = false; f.callback = null; },
    async clearLocationLog() { f.chamadas.push('clearLocationLog'); await espera(atrasoMs); f.log = []; },
    start(opcoes, callback) {
      f.chamadas.push('start');
      if (f.ligado) { setTimeout(() => callback(null, { code: 'ALREADY_STARTED', message: 'ja' }), 1); return 'cb'; }
      if (f.erroNoStart) { const e = f.erroNoStart; setTimeout(() => callback(null, e), 1); return 'cb'; }
      f.ligado = true; f.opcoes = opcoes; f.callback = callback;
      return 'cb';
    },
    async checkPermissions() { f.chamadas.push('checkPermissions'); await espera(atrasoMs); return { location: 'granted' }; },
    async getLocationLog({ afterId = 0, limit = 1000 } = {}) {
      f.chamadas.push('getLocationLog');
      if (f.logQuebrado) throw new Error('Could not read the location log');
      return { entries: f.log.filter((e) => e.id > afterId).slice(0, limit) };
    },
    // O GPS entregou um ponto: vai para o log (codigo nativo) e, se o WebView
    // estiver acordado, para o JavaScript.
    emitir(p) {
      if (!f.ligado) return;
      const loc = comoPlugin(p);
      if (f.opcoes.locationLog) f.log.push({ ...loc, id: f.proximoId++ });
      if (f.webviewVivo && f.callback) f.callback(loc);
    },
    // O sistema fechou o app: a gravacao morre, o log fica no disco.
    matar() { f.ligado = false; f.callback = null; },
  };
  return f;
}
function guardadoFalso() {
  const m = new Map();
  return {
    m,
    get: (k) => (m.has(k) ? JSON.parse(m.get(k)) : null),
    set: (k, v) => { m.set(k, JSON.stringify(v)); },
    del: (k) => { m.delete(k); },
  };
}

try {
  // ── Distancia ───────────────────────────────────────────────────────────
  perto('um grau de latitude da ~111,19 km', T.metros({ lat: 0, lng: 0 }, { lat: 1, lng: 0 }), 111194.9, 1);
  perto('distancia nula entre pontos iguais', T.metros({ lat: LAT0, lng: LNG0 }, { lat: LAT0, lng: LNG0 }), 0, 1e-9);
  perto('longitude encolhe com a latitude (cos)', T.metros({ lat: 60, lng: 0 }, { lat: 60, lng: 1 }), 55597, 30);

  // ── normalizar ──────────────────────────────────────────────────────────
  const n1 = T.normalizar({ latitude: -23.56171234, longitude: -46.65601234, time: 1800000000123.7, accuracy: 4.6 });
  ok('normalizar arredonda (6 casas, ms, metros)', n1.lat === -23.561712 && n1.lng === -46.656012 && n1.t === 1800000000124 && n1.acc === 5, JSON.stringify(n1));
  ok('sem precisao vira null, e nao zero', T.normalizar({ latitude: 1, longitude: 2, time: 5, accuracy: null }).acc === null);
  ok('lixo nao vira ponto', [null, {}, { latitude: 91, longitude: 0, time: 1 }, { latitude: 0, longitude: 0, time: 1 },
    { latitude: 'a', longitude: 2, time: 3 }, { latitude: 1, longitude: 2, time: null }, { latitude: 1, longitude: 181, time: 3 },
    { latitude: NaN, longitude: 2, time: 3 }].every((x) => T.normalizar(x) === null));

  // ── filtrar ─────────────────────────────────────────────────────────────
  const base = reta(100);                       // 99 trechos de 20 m
  let f = T.filtrar(base);
  ok('caminho limpo passa inteiro', f.pontos.length === 100 && Object.values(f.descartes).every((v) => v === 0), JSON.stringify(f.descartes));
  perto('km do caminho limpo', T.medir(f.pontos).metros, 1980, 1);

  const fora = [...base.slice(50).reverse(), ...base.slice(0, 50)];
  ok('pontos fora de ordem sao ordenados pelo tempo', T.filtrar(fora).pontos.every((p, i, a) => !i || p.t > a[i - 1].t) && T.filtrar(fora).pontos.length === 100);
  ok('o mesmo instante duas vezes conta uma', T.filtrar([...base, ...base]).pontos.length === 100);

  const comRuim = base.map((p, i) => (i === 40 ? { ...p, acc: 80 } : p));
  f = T.filtrar(comRuim);
  ok('ponto impreciso (80 m) sai', f.descartes.imprecisos === 1 && f.pontos.length === 99);
  ok('ponto sem precisao informada fica', T.filtrar(base.map((p) => ({ ...p, acc: null }))).pontos.length === 100);

  // Carro parado no sinal: 300 pontos tremendo a ate 4 m do mesmo lugar.
  const rnd = semente(7);
  const parado = Array.from({ length: 300 }, (_, i) => ({
    lat: LAT0 + ((rnd() - 0.5) * 8) / M_POR_GRAU, lng: LNG0 + ((rnd() - 0.5) * 8) / M_POR_GRAU, t: 1_800_000_000_000 + i * 1000, acc: 6,
  }));
  const brutoParado = T.medir(parado).metros;
  f = T.filtrar(parado);
  ok('o tremor do carro parado nao vira km', brutoParado > 500 && T.medir(f.pontos).metros < 20,
    `bruto ${Math.round(brutoParado)} m, filtrado ${Math.round(T.medir(f.pontos).metros)} m`);
  ok('e conta como "parados"', f.descartes.parados > 250, JSON.stringify(f.descartes));

  // Salto do GPS: um ponto a 3 km, 2 s depois.
  const comSalto = base.map((p, i) => (i === 30 ? { ...p, lng: p.lng + 0.03 } : p));
  f = T.filtrar(comSalto);
  ok('salto de 3 km em 2 s sai', f.descartes.saltos === 1 && f.pontos.length === 99, JSON.stringify(f.descartes));
  perto('e o km nao muda com o salto', T.medir(f.pontos).metros, 1980, 1);
  // O primeiro ponto errado (longe) nao pode prender o filtro para sempre.
  const comecoErrado = [{ ...base[0], lng: base[0].lng + 0.05, t: base[0].t - 2000 }, ...base];
  f = T.filtrar(comecoErrado);
  ok('ancora errada no comeco e trocada depois de 3 saltos', f.pontos.length >= 96 && f.descartes.saltos === 3, `${f.pontos.length} ${JSON.stringify(f.descartes)}`);
  perto('e o km fica o do caminho', T.medir(f.pontos).metros, 1980, 80);

  f = T.filtrar(base, { inicio: base[10].t, fim: base[89].t });
  ok('so o que esta entre o inicio e o fim da corrida (2 s de folga)', f.pontos.length === 82 && f.descartes.foraDaJanela === 18, `${f.pontos.length} ${JSON.stringify(f.descartes)}`);

  // ── medir: buracos ──────────────────────────────────────────────────────
  const antes = reta(30), depois = reta(30, { t0: antes[29].t + 90_000, lat: antes[29].lat + 600 / M_POR_GRAU });
  let m = T.medir([...antes, ...depois]);
  ok('andou 600 m em 90 s sem ponto: um buraco', m.buracos.length === 1 && m.buracos[0].segundos === 90 && Math.abs(m.buracos[0].metros - 600) <= 1, JSON.stringify(m.buracos));
  perto('o km soma o buraco em linha reta', m.metros, 580 + 600 + 580, 2);
  perto('e diz quanto do km veio de buraco', m.metrosEmBuracos, 600, 1);
  const semaforo = [...antes, ...reta(30, { t0: antes[29].t + 120_000, lat: antes[29].lat + 20 / M_POR_GRAU })];
  m = T.medir(semaforo);
  ok('2 min parado no sinal NAO e buraco', m.buracos.length === 0 && m.maiorIntervaloS === 120, JSON.stringify(m));
  ok('precisao media e mediana', T.medir(base).precisaoMediaM === 5 && T.medir(base).precisaoMedianaM === 5);
  ok('sem precisao em ponto nenhum: null', T.medir(base.map((p) => ({ ...p, acc: null }))).precisaoMediaM === null);
  ok('lista vazia e de um ponto nao quebram', T.medir([]).metros === 0 && T.medir([base[0]]).duracaoMs === 0);

  // ── simplificar ─────────────────────────────────────────────────────────
  ok('reta de 200 pontos vira 2', T.simplificar(reta(200)).length === 2);
  const esquina = [...reta(50), ...Array.from({ length: 50 }, (_, i) => ({
    lat: LAT0 + (49 * 20) / M_POR_GRAU, lng: LNG0 + ((i + 1) * 20) / (M_POR_GRAU * Math.cos((LAT0 * Math.PI) / 180)), t: 1_800_000_100_000 + i * 2000, acc: 5,
  }))];
  const s3 = T.simplificar(esquina);
  ok('uma esquina vira 3 pontos, com o canto no lugar', s3.length === 3 && T.metros(s3[1], esquina[49]) < 1, String(s3.length));
  const rz = semente(11);
  const torto = reta(400).map((p) => ({ ...p, lng: p.lng + ((rz() - 0.5) * 6) / M_POR_GRAU }));
  const st = T.simplificar(torto, 8);
  ok('ruido de ±3 m some com tolerancia de 8 m', st.length <= 6, String(st.length));
  ok('a primeira e a ultima ficam', st[0] === torto[0] && st[st.length - 1] === torto[399]);
  const zigue = reta(6000, { passoM: 15 }).map((p, i) => ({ ...p, lng: p.lng + ((i % 2) * 40) / M_POR_GRAU }));
  const cabe = T.simplificarAteCaber(zigue);
  ok('traco de 6 mil cantos cabe no teto de 500, afrouxando a tolerancia', cabe.pontos.length <= 500 && cabe.toleranciaM > 8, `${cabe.pontos.length} @ ${cabe.toleranciaM}`);
  ok('20 mil pontos nao estouram a pilha', T.simplificar(reta(20000, { passoM: 10 })).length === 2);

  // ── cortar as pontas ────────────────────────────────────────────────────
  const dois = reta(101);                        // 2.000 m
  const cortado = T.cortarPontas(dois, { inicioM: 300, fimM: 250 });
  perto('2.000 m menos 300 e 250 sobram 1.450', T.comprimento(cortado), 1450, 1);
  perto('a ponta nova do comeco fica a 300 m da saida de verdade', T.metros(dois[0], cortado[0]), 300, 1);
  perto('e a do fim, a 250 m da chegada de verdade', T.metros(dois[100], cortado[cortado.length - 1]), 250, 1);
  ok('nenhum ponto exibido a menos de 300 m da saida', cortado.every((p) => T.metros(dois[0], p) >= 299.5));
  ok('corrida de 700 m: sem as pontas nao sobra o minimo, nao mostra nada', T.cortarPontas(reta(36), { inicioM: 250, fimM: 250 }).length === 0);
  ok('lista vazia e de um ponto', T.cortarPontas([], { inicioM: 200, fimM: 200 }).length === 0 && T.cortarPontas([dois[0]], { inicioM: 200, fimM: 200 }).length === 0);
  // Corte no meio de um trecho longo (traco simplificado tem poucos pontos).
  const simples = T.simplificar(dois);
  perto('corta certo num traco de 2 pontos', T.comprimento(T.cortarPontas(simples, { inicioM: 300, fimM: 250 })), 1450, 1);
  const sorte = semente(3);
  const cortes = Array.from({ length: 200 }, () => T.sortearCortes(sorte));
  ok('cortes sorteados entre 200 e 400 m', cortes.every((c) => c.inicioM >= 200 && c.inicioM <= 400 && c.fimM >= 200 && c.fimM <= 400));
  ok('e variam de corrida para corrida', new Set(cortes.map((c) => c.inicioM)).size > 50);
  ok('extremos do sorteio', T.sortearCortes(() => 0).inicioM === 200 && T.sortearCortes(() => 0.999999).fimM === 400);

  // ── polyline ────────────────────────────────────────────────────────────
  const exemplo = [{ lat: 38.5, lng: -120.2 }, { lat: 40.7, lng: -120.95 }, { lat: 43.252, lng: -126.453 }];
  ok('codifica como o exemplo da documentacao do Google', T.codificar(exemplo) === '_p~iF~ps|U_ulLnnqC_mqNvxq`@', T.codificar(exemplo));
  ok('decodifica de volta', JSON.stringify(T.decodificar('_p~iF~ps|U_ulLnnqC_mqNvxq`@')) === JSON.stringify(exemplo));
  const ida = T.decodificar(T.codificar(esquina));
  ok('ida e volta com erro de menos de 1,5 m', ida.length === esquina.length && ida.every((p, i) => T.metros(p, esquina[i]) < 1.5));
  ok('vazio da vazio', T.codificar([]) === '' && T.decodificar('').length === 0);

  // ── desenho ─────────────────────────────────────────────────────────────
  const svg = T.paraSvg(esquina, { largura: 320, altura: 180, margem: 14 });
  const nums = svg.d.match(/-?\d+(\.\d+)?/g).map(Number);
  const xs = nums.filter((_, i) => i % 2 === 0), ys = nums.filter((_, i) => i % 2 === 1);
  ok('o desenho cabe no quadro, com a margem', Math.min(...xs) >= 14 - 0.1 && Math.max(...xs) <= 306.1 && Math.min(...ys) >= 14 - 0.1 && Math.max(...ys) <= 166.1, svg.d.slice(0, 60));
  ok('norte para cima: a saida (sul) fica embaixo', svg.inicio[1] > svg.fim[1] - 0.01 && svg.inicio[1] === Math.max(...ys));
  ok('leste para a direita: a chegada fica a direita', svg.fim[0] > svg.inicio[0]);
  perto('mesma escala nos dois eixos (o L de 980 x 1.000 m)', (Math.max(...xs) - Math.min(...xs)) / (Math.max(...ys) - Math.min(...ys)), 1000 / 980, 0.02);
  ok('comeca com M e segue com L', /^M[\d.]+ [\d.]+( L[\d.]+ [\d.]+)+$/.test(svg.d), svg.d.slice(0, 40));
  ok('menos de dois pontos: sem desenho', T.paraSvg([esquina[0]]) === null && T.paraSvg([]) === null && T.paraSvg(null) === null);
  ok('reta vertical nao divide por zero', Number.isFinite(T.paraSvg(reta(10)).inicio[0]));

  // ── do bruto ao exibido ─────────────────────────────────────────────────
  const rr = semente(21);
  const corridaReal = [...reta(300, { passoM: 12, dtS: 1 }), ...parado.map((p, i) => ({ ...p, lat: p.lat + (299 * 12) / M_POR_GRAU, t: 1_800_000_300_000 + i * 1000 }))]
    .map((p) => ({ ...p, lat: p.lat + ((rr() - 0.5) * 4) / M_POR_GRAU }));
  const pr = T.processar(corridaReal, { inicio: corridaReal[0].t, fim: corridaReal[corridaReal.length - 1].t, cortes: { inicioM: 250, fimM: 300 } });
  perto('3,59 km de rua mais 5 min parado: o km fica perto do real (ate 5% a mais)', pr.medida.metros, 3588 * 1.02, 3588 * 0.035);
  ok('o traco tem poucos pontos', pr.traco.length <= 12, String(pr.traco.length));
  ok('o exibido e mais curto que o traco inteiro', T.comprimento(pr.exibido) < T.comprimento(pr.traco) - 500);

  // ── Gravador ────────────────────────────────────────────────────────────
  const INICIO = '2027-01-15T12:00:00.000Z';
  const T0 = new Date(INICIO).getTime();
  const rota = reta(200, { passoM: 15, dtS: 1, t0: T0 + 5000 });     // 2.985 m em 199 s
  const FIM = rota[199].t + 3000;
  const novo = (extra = {}) => {
    const plugin = extra.plugin || pluginFalso();
    const guardar = extra.guardar || guardadoFalso();
    let relogio = extra.agora ?? T0 + 1000;
    const g = T.criarGravador({ plugin, guardar, agora: () => relogio, aleatorio: semente(5), prazoMs: extra.prazoMs ?? 500, opcoes: extra.opcoes });
    return { plugin, guardar, g, relogio: (v) => { relogio = v; } };
  };

  // Comecar: a ordem dos pedidos e a barreira.
  let a = novo();
  let resolvido = false;
  const pedido = a.g.iniciar(INICIO, { precisao: 'precisa', plataforma: 'android' }).then((r) => { resolvido = true; return r; });
  await espera(1);
  ok('o iniciar() nao resolve antes de o plugin responder', !resolvido);
  let r = await pedido;
  ok('comecar: para, limpa o log, liga e espera a barreira, nesta ordem', a.plugin.chamadas.join(',') === 'stop,clearLocationLog,start,checkPermissions', a.plugin.chamadas.join(','));
  ok('comecar devolve ok e marca a corrida', r.ok === true && a.g.gravando() === INICIO);
  ok('ARMADILHA do iPhone: o plugin nunca pede permissao (requestPermissions false)', a.plugin.opcoes.requestPermissions === false);
  ok('grava em segundo plano (backgroundMessage) e no log nativo', !!a.plugin.opcoes.backgroundMessage && a.plugin.opcoes.locationLog === true && a.plugin.opcoes.distanceFilter === 10);
  ok('sem ponto velho (stale false) e sem url (nada vai a servidor)', a.plugin.opcoes.stale === false && !('url' in a.plugin.opcoes));
  ok('o estado ja esta guardado antes do primeiro ponto', a.guardar.get('trajeto').corrida === INICIO);
  r = await a.g.iniciar(INICIO);
  ok('comecar de novo a mesma corrida nao religa o plugin', r.ja === true && a.plugin.chamadas.filter((c) => c === 'start').length === 1);

  // Pontos pelas duas fontes; encerrar.
  rota.forEach((p) => a.plugin.emitir(p));
  ok('os pontos da tela sao guardados aos poucos', a.guardar.get('trajeto').pontos.length >= 195, String(a.guardar.get('trajeto').pontos.length));
  let fim = await a.g.fechar(INICIO, { fim: FIM, kmGoogle: 2.7 });
  ok('encerrar para o plugin', a.plugin.ligado === false && a.g.gravando() === null);
  perto('km pelo GPS', fim.resumo.km, 2.985, 0.011);
  ok('as duas fontes, sem contar o mesmo ponto duas vezes', fim.resumo.fonte === 'log_e_js' && fim.resumo.pontos.log === 200 && fim.resumo.pontos.js === 200 && fim.resumo.pontos.unidos === 200, JSON.stringify(fim.resumo.pontos));
  ok('resumo: duracao, precisao e nenhum buraco', fim.resumo.duracaoS === 207 && fim.resumo.precisaoMediaM === 5 && fim.resumo.buracos === 0 && fim.resumo.precisao === 'precisa', JSON.stringify(fim.resumo));
  ok('o km da rota do Google vai junto, para comparar', fim.resumo.kmGoogle === 2.7);
  ok('o resultado fica guardado e volta pelo resultado()', a.g.resultado(INICIO).resumo.km === fim.resumo.km && a.g.resultado('outra') === null);
  const inteiro = T.decodificar(fim.traco), mostrado = T.decodificar(fim.exibido);
  ok('cortes entre 200 e 400 m em cada ponta', [fim.cortes.inicioM, fim.cortes.fimM].every((c) => c >= 200 && c <= 400), JSON.stringify(fim.cortes));
  perto('o exibido comeca depois do corte', T.metros(inteiro[0], mostrado[0]), fim.cortes.inicioM, 2);
  perto('e termina antes do corte do fim', T.metros(inteiro[inteiro.length - 1], mostrado[mostrado.length - 1]), fim.cortes.fimM, 2);
  ok('nenhuma coordenada no resumo (so numeros)', !/-23\.|-46\./.test(JSON.stringify(fim.resumo)));

  // "Voltar para a corrida": continua, sem limpar o log, e os cortes nao mudam.
  r = await a.g.iniciar(INICIO, { retomada: true, precisao: 'precisa' });
  ok('retomar nao limpa o log', r.ok && a.plugin.chamadas.filter((c) => c === 'clearLocationLog').length === 1 && a.plugin.log.length === 200);
  const mais = reta(50, { passoM: 15, dtS: 1, t0: FIM + 2000, lat: rota[199].lat + 15 / M_POR_GRAU });
  mais.forEach((p) => a.plugin.emitir(p));
  const fim2 = await a.g.fechar(INICIO, { fim: mais[49].t + 1000 });
  ok('o segundo encerramento soma o trecho novo', fim2.resumo.km > fim.resumo.km + 0.7 && fim2.resumo.retomadas === 1, `${fim2.resumo.km} ${fim2.resumo.retomadas}`);
  ok('os cortes sao os mesmos do primeiro encerramento', JSON.stringify(fim2.cortes) === JSON.stringify(fim.cortes));

  // Descartar: nada sobra.
  await a.g.descartar();
  ok('descartar apaga o guardado, o resultado e o log do plugin', a.guardar.get('trajeto') === null && a.guardar.get('trajeto_final') === null && a.plugin.log.length === 0 && !a.plugin.ligado);
  ok('depois de descartar, nao ha gravacao nem resultado', !a.g.temGravacao(INICIO) && a.g.resultado(INICIO) === null);

  // WebView pausado (o caso real com o Waze na frente): so o log nativo tem os pontos.
  a = novo();
  await a.g.iniciar(INICIO);
  rota.slice(0, 20).forEach((p) => a.plugin.emitir(p));
  a.plugin.webviewVivo = false;
  rota.slice(20).forEach((p) => a.plugin.emitir(p));
  fim = await a.g.fechar(INICIO, { fim: FIM });
  ok('com o WebView pausado, o caminho inteiro sai do log nativo', fim.resumo.pontos.log === 200 && fim.resumo.pontos.js === 20 && Math.abs(fim.resumo.km - 2.985) < 0.011, JSON.stringify(fim.resumo.pontos));

  // Log ilegivel: vale o que chegou pela tela.
  a = novo();
  await a.g.iniciar(INICIO);
  rota.forEach((p) => a.plugin.emitir(p));
  a.plugin.logQuebrado = true;
  fim = await a.g.fechar(INICIO, { fim: FIM });
  ok('sem conseguir ler o log, usa os pontos da tela e avisa', fim.resumo.fonte === 'so_js' && fim.resumo.logLido === false && Math.abs(fim.resumo.km - 2.985) < 0.011, JSON.stringify(fim.resumo.pontos));

  // O sistema fechou o app no meio: outro gravador (pagina nova), mesmo disco.
  a = novo();
  await a.g.iniciar(INICIO, { precisao: 'precisa', plataforma: 'ios' });
  rota.slice(0, 80).forEach((p) => a.plugin.emitir(p));
  a.plugin.matar();
  rota.slice(80, 140).forEach((p) => a.plugin.emitir(p));       // app morto: ninguem grava
  const b = novo({ plugin: a.plugin, guardar: a.guardar });
  ok('pagina nova: sabe que a corrida tinha gravacao', b.g.temGravacao(INICIO) && b.g.gravando() === null);
  const antesDeRetomar = a.plugin.chamadas.filter((c) => c === 'clearLocationLog').length;
  r = await b.g.iniciar(INICIO, { retomada: true, precisao: 'precisa', plataforma: 'ios' });
  ok('retoma sem limpar o log', r.ok && a.plugin.chamadas.filter((c) => c === 'clearLocationLog').length === antesDeRetomar && a.plugin.log.length === 80);
  rota.slice(140).forEach((p) => a.plugin.emitir(p));
  fim = await b.g.fechar(INICIO, { fim: FIM });
  ok('o trecho sem gravar aparece como buraco, e o km segue em linha reta', fim.resumo.buracos === 1 && fim.resumo.maiorBuracoS === 61 && fim.resumo.retomadas === 1 && Math.abs(fim.resumo.km - 2.985) < 0.011,
    JSON.stringify({ b: fim.resumo.buracos, s: fim.resumo.maiorBuracoS, r: fim.resumo.retomadas, km: fim.resumo.km }));
  perto('e diz quantos km ficaram sem gravar', fim.resumo.kmEmBuracos, 0.915, 0.011);
  ok('a plataforma fica no resumo', fim.resumo.plataforma === 'ios');

  // Corrida nova: o log da anterior nao entra.
  const OUTRA = '2027-01-15T13:00:00.000Z';
  r = await b.g.iniciar(OUTRA);
  ok('corrida nova limpa o log da anterior', r.ok && a.plugin.log.length === 0 && b.guardar.get('trajeto').corrida === OUTRA);
  ok('e a gravacao da anterior nao serve para a nova', !b.g.temGravacao(INICIO));
  await b.g.descartar();

  // Erro do plugin ao ligar (sem permissao): devolve o motivo e nao fica "gravando".
  a = novo();
  a.plugin.erroNoStart = { code: 'NOT_AUTHORIZED', message: 'User denied location permission' };
  r = await a.g.iniciar(INICIO);
  ok('plugin recusa (NOT_AUTHORIZED): motivo de volta, nada gravando', r.ok === false && r.motivo === 'NOT_AUTHORIZED' && a.g.gravando() === null, JSON.stringify(r));
  ok('e o plugin e parado, para o proximo start() nao bater em ALREADY_STARTED', a.plugin.chamadas.at(-1) === 'stop');
  fim = await a.g.fechar(INICIO, { fim: FIM });
  ok('o motivo aparece no resultado, sem pontos', fim.resumo.erros.includes('NOT_AUTHORIZED') && fim.resumo.pontos.filtrados === 0 && fim.resumo.km === 0 && fim.exibido === '', JSON.stringify(fim.resumo.erros));

  // Falha antes do plugin (permissao negada no app): fica anotada.
  a = novo();
  a.g.anotarFalha(INICIO, 'sem_permissao', { plataforma: 'android' });
  fim = await a.g.fechar(INICIO, { fim: FIM });
  ok('falha anotada sem ligar o plugin', fim.resumo.erros.join() === 'sem_permissao' && fim.resumo.plataforma === 'android' && !a.plugin.chamadas.includes('start'));
  a = novo();
  fim = await a.g.fechar(INICIO, { fim: FIM });
  ok('encerrar sem nunca ter gravado: "sem_gravacao"', fim.resumo.erros.join() === 'sem_gravacao' && fim.resumo.fonte === 'nenhuma');

  // Sem plugin (navegador): nao quebra.
  const semPlugin = T.criarGravador({ plugin: undefined, guardar: guardadoFalso() });
  r = await semPlugin.iniciar(INICIO);
  ok('sem plugin: recusa com motivo, e parar/descartar nao quebram', r.motivo === 'sem_plugin' && (await semPlugin.parar()) === false && (await semPlugin.descartar()) === undefined);

  // Localizacao aproximada (iPhone com "Localização precisa" desligada): precisao de km.
  a = novo();
  await a.g.iniciar(INICIO, { precisao: 'desconhecida', plataforma: 'ios' });
  rota.slice(0, 5).map((p) => ({ ...p, acc: 3000 })).forEach((p) => a.plugin.emitir(p));
  fim = await a.g.fechar(INICIO, { fim: FIM });
  ok('precisao de quilometros: marca "aproximada" e nao desenha', fim.resumo.precisao === 'aproximada' && fim.resumo.pontos.filtrados === 0 && fim.resumo.descartes.imprecisos === 5, JSON.stringify(fim.resumo));
  a = novo();
  await a.g.iniciar(INICIO, { precisao: 'desconhecida', plataforma: 'ios' });
  rota.forEach((p) => a.plugin.emitir(p));
  fim = await a.g.fechar(INICIO, { fim: FIM });
  ok('precisao de metros: o iPhone passa de "desconhecida" a "precisa"', fim.resumo.precisao === 'precisa');

  // Ponto de fora da corrida (antes do inicio, depois do fim) nao entra.
  a = novo();
  await a.g.iniciar(INICIO);
  [...reta(10, { t0: T0 - 60_000 }), ...rota, ...reta(10, { t0: FIM + 60_000, lat: rota[199].lat })].forEach((p) => a.plugin.emitir(p));
  fim = await a.g.fechar(INICIO, { fim: FIM });
  ok('pontos de antes do inicio e de depois do fim ficam de fora', fim.resumo.pontos.unidos === 200 && Math.abs(fim.resumo.km - 2.985) < 0.011, JSON.stringify(fim.resumo.pontos));

  // Ponto atrasado de uma gravacao ja parada nao entra na seguinte.
  a = novo();
  await a.g.iniciar(INICIO);
  const callbackVelho = a.plugin.callback;
  await a.g.parar();
  await a.g.iniciar(OUTRA);
  callbackVelho(comoPlugin(rota[0]));
  ok('callback de uma gravacao antiga e ignorado', a.guardar.get('trajeto').pontos.length === 0);
  await a.g.descartar();

  // Apagar uma corrida e comecar outra em seguida: os pedidos nao se cruzam.
  a = novo();
  await a.g.iniciar(INICIO);
  a.plugin.chamadas.length = 0;
  const apagando = a.g.descartar();
  const comecando = a.g.iniciar(OUTRA);
  await Promise.all([apagando, comecando]);
  const ordem = a.plugin.chamadas.join(',');
  ok('descartar e iniciar em seguida: o "limpar" do descarte nunca vem depois do "start" da nova',
    ordem === 'stop,clearLocationLog,stop,clearLocationLog,start,checkPermissions', ordem);
  rota.slice(0, 3).map((p) => ({ ...p, t: new Date(OUTRA).getTime() + p.t - T0 })).forEach((p) => a.plugin.emitir(p));
  ok('e os primeiros pontos da nova ficam no log', a.plugin.log.length === 3 && a.g.gravando() === OUTRA);
  await a.g.descartar();

  // Plugin que nao responde: nada trava.
  a = novo({ prazoMs: 40 });
  a.plugin.stopTravado = true;
  const t0 = Date.now();
  r = await a.g.iniciar(INICIO);
  ok('stop() que nunca responde nao trava o comecar', r.ok === true && Date.now() - t0 < 1500, `${Date.now() - t0} ms`);
  fim = await Promise.race([a.g.fechar(INICIO, { fim: FIM }), espera(2000).then(() => null)]);
  ok('nem o encerrar', fim !== null);

  // Parada de seguranca: corrida esquecida aberta.
  a = novo();
  await a.g.iniciar(INICIO);
  let avisado = null;
  a.g.aoPararSozinho((motivo) => { avisado = motivo; });
  ok('dentro do limite, segue gravando', a.g.conferirLimite() === false && a.plugin.ligado);
  a.relogio(T0 + 6 * 3600000 + 1000);
  ok('passou de 6 horas: para sozinho', a.g.conferirLimite() === true);
  await espera(30);
  ok('o plugin foi parado, a tela foi avisada e o motivo ficou anotado', !a.plugin.ligado && avisado === 'limite_de_tempo' && a.guardar.get('trajeto').erros.includes('limite_de_tempo'));
  r = await a.g.iniciar(INICIO, { retomada: true });
  ok('e nao religa uma corrida que passou do limite', r.ok === false && r.motivo === 'limite_de_tempo' && !a.plugin.ligado);
  // O limite tambem dispara quando chega um ponto.
  a = novo();
  await a.g.iniciar(INICIO);
  a.relogio(T0 + 7 * 3600000);
  a.plugin.emitir(rota[0]);
  await espera(30);
  ok('o ponto que chega depois do limite para a gravacao', !a.plugin.ligado && a.g.gravando() === null);

  // Teto de pontos guardados pela tela.
  a = novo({ opcoes: { maxPontosBrutos: 50 } });
  await a.g.iniciar(INICIO);
  rota.forEach((p) => a.plugin.emitir(p));
  ok('teto de pontos: para de guardar e marca "cheio"', a.guardar.get('trajeto').pontos.length === 50 && a.plugin.opcoes.locationLogMaxEntries === 50);
  fim = await a.g.fechar(INICIO, { fim: FIM });
  ok('e o resumo diz que encheu', fim.resumo.cheio === true);

  // Guardado estragado nao derruba nada.
  a = novo();
  a.guardar.set('trajeto', { corrida: INICIO, pontos: 'x' });
  a.guardar.set('trajeto_final', { corrida: INICIO });
  ok('guardado estragado e ignorado', !a.g.temGravacao(INICIO) && a.g.resultado(INICIO) === null);
  r = await a.g.iniciar(INICIO, { retomada: true });
  ok('e a gravacao comeca do zero', r.ok && a.guardar.get('trajeto').pontos.length === 0);

  // Tamanho: o traco de uma corrida longa cabe em poucos KB.
  const longa = reta(4000, { passoM: 10, dtS: 1, t0: T0 + 5000 }).map((p, i) => ({ ...p, lng: p.lng + (Math.sin(i / 40) * 300) / M_POR_GRAU }));
  a = novo();
  await a.g.iniciar(INICIO);
  longa.forEach((p) => a.plugin.emitir(p));
  fim = await a.g.fechar(INICIO, { fim: longa[3999].t + 1000 });
  ok('corrida de ~40 km: traco com ate 500 pontos e menos de 4 KB', fim.resumo.pontos.traco <= 500 && fim.resumo.tamanho.traco < 4000, JSON.stringify(fim.resumo.tamanho));

  // ── Taximetro do app: a conta ──────────────────────────────────────────
  // Tarifa de exemplo: bandeirada 6, km 3 (b1) e 4 (b2), hora parada 36.
  // Transicao: 36/3 = 12 km/h na bandeira 1; 36/4 = 9 km/h na 2.
  const TARIFA = { bandeirada: 6, km1: 3, km2: 4, hora: 36 };
  const andando = reta(101, { passoM: 20, dtS: 2, t0: T0 });          // 2.000 m em 200 s, a 36 km/h
  const fimAndando = andando[100].t;
  let x = T.taximetro(andando, { inicio: T0, fim: fimAndando, tarifa: TARIFA, bandeira: 1 });
  perto('taximetro: andando, bandeirada + km', x.valor, 12, 0.02);
  ok('taximetro: andando nao cobra tempo', x.segundosParado === 0 && x.valorTempo === 0 && Math.abs(x.kmCobrado - 2) < 0.005, JSON.stringify(x));
  ok('taximetro: velocidade de transicao = hora parada / km', x.transicaoKmh === 12);
  x = T.taximetro(andando, { inicio: T0, fim: fimAndando + 300000, tarifa: TARIFA, bandeira: 1 });
  perto('taximetro: 5 min parado no fim somam hora parada', x.valor, 15, 0.02);
  ok('taximetro: e o tempo parado aparece', x.segundosParado === 300 && Math.abs(x.valorTempo - 3) < 0.001);
  x = T.taximetro(andando, { inicio: T0 - 60000, fim: fimAndando, tarifa: TARIFA, bandeira: 1 });
  perto('taximetro: a espera antes de sair conta como parado', x.valor, 12.6, 0.02);
  x = T.taximetro(andando, { inicio: T0, fim: fimAndando, tarifa: TARIFA, bandeira: 2 });
  perto('taximetro: bandeira 2 usa o km da bandeira 2', x.valor, 14, 0.02);
  ok('taximetro: e diz qual bandeira e a transicao dela', x.bandeira === 2 && x.transicaoKmh === 9);
  const devagar = reta(51, { passoM: 10, dtS: 5, t0: T0 });           // 500 m em 250 s, a 7,2 km/h
  x = T.taximetro(devagar, { inicio: T0, fim: devagar[50].t, tarifa: TARIFA, bandeira: 1 });
  perto('taximetro: abaixo da transicao cobra tempo, e nao km', x.valor, 8.5, 0.02);
  ok('taximetro: o km andado devagar conta no total, nao no cobrado', Math.abs(x.km - 0.5) < 0.005 && x.kmCobrado === 0 && x.segundosParado === 250, JSON.stringify(x));
  x = T.taximetro(devagar, { inicio: T0, fim: devagar[50].t, tarifa: { ...TARIFA, hora: 0 }, bandeira: 1 });
  perto('taximetro: sem hora parada, tudo e km', x.valor, 7.5, 0.02);
  x = T.taximetro([], { inicio: T0, fim: T0 + 600000, tarifa: TARIFA, bandeira: 1 });
  ok('taximetro: sem ponto nenhum so ha bandeirada e tempo, e ele avisa (0 pontos)', Math.abs(x.valor - 12) < 0.001 && x.pontos === 0 && x.km === 0);
  ok('taximetro: sem tarifa de km nao ha conta', T.taximetro(andando, { inicio: T0, fim: fimAndando, tarifa: { bandeirada: 6, hora: 36 } }) === null
     && T.taximetro(andando, { inicio: T0, fim: fimAndando, tarifa: null }) === null
     && T.taximetro(andando, { inicio: T0, fim: fimAndando, tarifa: { ...TARIFA, km1: 0 } }) === null);
  // Buraco (o app ficou sem gravar com o carro andando): cobra a reta entre os dois pontos, por km.
  const comBuraco = [...reta(11, { passoM: 20, dtS: 2, t0: T0 }), ...reta(11, { passoM: 20, dtS: 2, t0: T0 + 320000, lat: LAT0 + 3200 / M_POR_GRAU })];
  x = T.taximetro(comBuraco, { inicio: T0, fim: comBuraco[21].t, tarifa: TARIFA, bandeira: 1 });
  perto('taximetro: trecho sem gravar e cobrado pela reta', x.kmCobrado, 3.4, 0.01);

  // ── Taximetro no gravador: sai junto com o trajeto, e o valor ao vivo ──
  a = novo();
  await a.g.iniciar(INICIO, { precisao: 'precisa' });
  const afterIds = [];
  const lerLog = a.plugin.getLocationLog;
  a.plugin.getLocationLog = (o) => { afterIds.push(o.afterId); return lerLog(o); };
  a.plugin.webviewVivo = false;                     // o Waze na frente: so o log nativo recebe
  rota.slice(0, 50).forEach((p) => a.plugin.emitir(p));
  let vivos = await a.g.parcial(INICIO);
  ok('ao vivo: os pontos do log chegam sem parar a gravacao', vivos.length === 50 && a.plugin.ligado && a.g.gravando() === INICIO);
  rota.slice(50, 80).forEach((p) => a.plugin.emitir(p));
  vivos = await a.g.parcial(INICIO);
  ok('ao vivo: a segunda leitura so pede o que chegou depois', vivos.length === 80 && afterIds[0] === 0 && afterIds[afterIds.length - 1] === 50, afterIds.join(','));
  a.plugin.webviewVivo = true;
  rota.slice(80).forEach((p) => a.plugin.emitir(p));
  vivos = await a.g.parcial(INICIO);
  ok('ao vivo: junta o log e a tela sem repetir ponto', vivos.length === 200);
  const aoVivo = T.taximetro(T.filtrar(vivos, { inicio: T0, fim: FIM }).pontos, { inicio: T0, fim: FIM, tarifa: TARIFA, bandeira: 1 });
  fim = await a.g.fechar(INICIO, { fim: FIM, tarifa: TARIFA, bandeira: 1 });
  // 6 + 2,985 km x 3 + (5 s antes + 3 s depois) de hora parada a 36.
  perto('fechar com a tarifa devolve o valor do taximetro', fim.taximetro.valor, 15.035, 0.03);
  perto('e o valor ao vivo, no mesmo instante, e o mesmo', aoVivo.valor, fim.taximetro.valor, 0.001);
  ok('o resumo leva so os numeros do taximetro', fim.resumo.taximetro.bandeira === 1 && Math.abs(fim.resumo.taximetro.valor - 15.04) < 0.02
     && fim.resumo.taximetro.transicaoKmh === 12 && !/-23\.|-46\./.test(JSON.stringify(fim.resumo)), JSON.stringify(fim.resumo.taximetro));
  ok('o resumo diz quando o carro andou pela ultima vez', fim.resumo.ultimoMovimento === rota[199].t);
  const semTarifa = await a.g.fechar(INICIO, { fim: FIM });
  ok('fechar sem tarifa (taximetro desligado) nao calcula valor', semTarifa.taximetro === null && semTarifa.resumo.taximetro === null);
  // Corrida esquecida aberta: fechar de novo, na hora em que o carro parou.
  const esquecida = await a.g.fechar(INICIO, { fim: FIM + 3600000, tarifa: TARIFA, bandeira: 1 });
  perto('uma hora parada a mais custa uma hora parada', esquecida.taximetro.valor - fim.taximetro.valor, 36, 0.01);
  const corrigida = await a.g.fechar(INICIO, { fim: esquecida.resumo.ultimoMovimento, tarifa: TARIFA, bandeira: 1 });
  ok('fechar na hora do ultimo movimento tira o tempo esquecido, com os mesmos cortes', corrigida.taximetro.valor < fim.taximetro.valor + 0.001
     && JSON.stringify(corrigida.cortes) === JSON.stringify(fim.cortes) && corrigida.exibido === fim.exibido, `${corrigida.taximetro.valor} ${fim.taximetro.valor}`);
  await a.g.descartar();
  a.plugin.getLocationLog = lerLog;
  await a.g.iniciar(INICIO);
  rota.slice(0, 10).forEach((p) => a.plugin.emitir(p));
  ok('ao vivo: corrida nova nao herda os pontos da anterior', (await a.g.parcial(INICIO)).length === 10);

  // ── O traco que vai no recibo, de volta a pontos ──
  const noRecibo = T.doRecibo(fim.exibido);
  ok('doRecibo devolve os pontos do traco exibido', noRecibo.length === T.decodificar(fim.exibido).length && noRecibo.length >= 2);
  ok('doRecibo recusa o que nao e traco', [null, undefined, 42, '', 'abc', '<svg onload=x>', 'a b', 'x'.repeat(8001), '\u00e7\u00e3o~~~~'].every((v) => T.doRecibo(v).length === 0));
  ok('doRecibo recusa coordenada fora do mundo', T.doRecibo(T.codificar([{ lat: 95, lng: 10 }, { lat: 96, lng: 11 }])).length === 0);
  const forma = T.paraSvg(noRecibo, { largura: 189, altura: 112, margem: 12 });
  ok('paraSvg devolve tambem os pontos na tela, dentro da caixa', forma.pontos.length === noRecibo.length
     && forma.pontos.every(([px, py]) => px >= 0 && px <= 189 && py >= 0 && py <= 112), JSON.stringify(forma.pontos.slice(0, 3)));
  ok('escala do desenho: o maior comprimento redondo que cabe', T.escalaDoDesenho(8.3).texto === '500 m' && T.escalaDoDesenho(25, 70).texto === '1 km'
     && T.escalaDoDesenho(0.5, 70).texto === '20 m' && T.escalaDoDesenho(0) === null && T.escalaDoDesenho(0.01) === null);
} catch (e) {
  linhas.push(`FALHA excecao: ${e && e.stack || e}`);
}

// Guarda: duas funcoes com o mesmo nome no mesmo arquivo. O JavaScript aceita
// calado e fica com a de baixo. Foi assim que o redesenho do recibo com o mapa
// de ruas (build 34) nunca rodou: ja havia uma redesenharReciboAberto mais abaixo.
// (No trajeto.js e no caixa.js as funcoes ficam um nivel para dentro, no bloco do modulo.)
for (const [arquivo, recuo] of [['app.js', ''], ['pdf.js', ''], ['trajeto.js', '  '], ['caixa.js', '  ']]) {
  const fonte = fs.readFileSync(path.join(AQUI, '..', 'www', arquivo), 'utf8');
  const nomes = [...fonte.matchAll(new RegExp(`^${recuo}(?:async )?function\\*? ([A-Za-z0-9_$]+)`, 'gm'))].map((m) => m[1]);
  const repetidas = [...new Set(nomes.filter((n, i) => nomes.indexOf(n) !== i))];
  ok(`${arquivo}: nenhuma funcao declarada duas vezes`, nomes.length > 0 && repetidas.length === 0, repetidas.join(', '));
}

console.log(linhas.join('\n'));
const falhas = linhas.filter((l) => !l.startsWith('OK'));
console.log(`\n${falhas.length ? `FALHAS: ${falhas.length}` : `Tudo certo (${linhas.length}).`}`);
process.exit(falhas.length ? 1 : 0);
