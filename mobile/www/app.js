/* Recibo Táxi — app offline-first.
 *
 * A regra que organiza tudo: emitir recibo NUNCA depende de rede. O aparelho
 * gera o rid, monta o recibo e guarda local. A sincronização é um detalhe que
 * acontece depois — e, se falhar, tenta de novo sem duplicar nada, porque o
 * servidor trata o mesmo rid como o mesmo recibo.
 */

const API = (location.protocol === 'capacitor:' || location.hostname === 'localhost')
  ? 'https://recibo-taxi.vercel.app'
  : '';

// Endereco que o passageiro ve: no QR, no WhatsApp e no PDF. E o dominio
// proprio, nao o da API — o mesmo site responde nos dois, e o link que
// circula tem de ser o da marca (e o que o canonical do site aponta).
const SITE = 'https://www.recibotaxi.com.br';

const RID_TAMANHO = 14;

// Plugins nativos do Capacitor. No navegador não existem, e tudo tem
// alternativa — o app roda igual nos dois lugares.
const P = () => (window.Capacitor && window.Capacitor.Plugins) || {};
const nativo = () => !!(window.Capacitor && window.Capacitor.isNativePlatform && window.Capacitor.isNativePlatform());
const plataforma = () => (window.Capacitor && window.Capacitor.getPlatform
  ? window.Capacitor.getPlatform() : 'web');

// Cada loja e um app diferente dentro do RevenueCat, entao cada uma tem a sua
// chave publica. Vazia significa "ainda nao configurada" — e nao erro.
const chaveDaLoja = () => (window.RC_CHAVES || {})[plataforma()] || '';


async function temRede() {
  const net = P().Network;
  if (net) {
    try { return (await net.getStatus()).connected; } catch {}
  }
  return navigator.onLine;
}

function vibrar(estilo = 'MEDIUM') {
  try { P().Haptics?.impact({ style: estilo }); } catch {}
}

// ── Armazenamento ──────────────────────────────────────────────────────────
const Guardado = {
  get: (k) => { try { return JSON.parse(localStorage.getItem(k)); } catch { return null; } },
  set: (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} },
  del: (k) => { try { localStorage.removeItem(k); } catch {} },
};

// Versao 2 (app 1.8): a loja dos lancamentos do caixa. Versao 3 (app 1.9): a
// dos logos do motorista. Versao 4 (app 1.9): a dos mapas de ruas do trajeto.
// Quem vem de uma anterior ganha a loja nova e fica com o resto como estava.
//
// O banco do aparelho pode parar de responder. No iPhone e uma falha conhecida
// do WebKit: depois de um tempo com o app em segundo plano (a corrida inteira,
// com o Waze na frente), a pagina perde a ligacao com o IndexedDB ("Connection
// to Indexed Database server lost. Refresh the page to try again") e todo
// pedido falha, ou nem responde, ate a pagina recarregar. Foi o "Gerar recibo"
// que nao reagia no build 34 (07/12/2026). Por isso:
//   * cada abertura tem prazo e uma segunda tentativa;
//   * nenhuma tela espera pelo banco para abrir (ver irParaEmitir);
//   * quando o banco falha de vez, o app recarrega a pagina sozinho, se nao ha
//     nada digitado a perder (ver recuperarBanco). A corrida, o valor e a
//     chegada vivem no localStorage e voltam como estavam.
// (O teste encurta o prazo por window.PRAZO_DO_BANCO_MS.)
const prazoDoBanco = () => window.PRAZO_DO_BANCO_MS || 5000;

function abrirBancoUmaVez() {
  return new Promise((ok, falha) => {
    let decidido = false;
    let prazo = null;
    const decidir = (fn, valor) => { if (decidido) return; decidido = true; clearTimeout(prazo); fn(valor); };
    let req;
    try { req = indexedDB.open('recibo-taxi', 4); } catch (e) { falha(e); return; }
    prazo = setTimeout(() => decidir(falha, new DOMException('O banco do aparelho não respondeu', 'TimeoutError')), prazoDoBanco());
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains('recibos')) {
        const loja = db.createObjectStore('recibos', { keyPath: 'rid' });
        loja.createIndex('pendente', 'pendente');
      }
      // Sem indice: booleano nao e chave valida no IndexedDB (um indice de
      // "pendente" nao acharia nada). Le tudo e filtra; o volume e pequeno.
      if (!db.objectStoreNames.contains('lancamentos')) {
        db.createObjectStore('lancamentos', { keyPath: 'id' });
      }
      // O JPEG do logo, por id (o mesmo id que o recibo guarda em logo_id).
      if (!db.objectStoreNames.contains('logos')) {
        db.createObjectStore('logos', { keyPath: 'id' });
      }
      // O JPEG do mapa de ruas do trajeto, por recibo.
      if (!db.objectStoreNames.contains('mapas')) {
        db.createObjectStore('mapas', { keyPath: 'rid' });
      }
    };
    req.onsuccess = () => {
      const db = req.result;
      // Chegou depois do prazo: ninguem mais espera por esta conexao.
      if (decidido) { db.close(); return; }
      // Cada chamada abre uma conexao, que fecha quando a transacao dela acaba
      // (ver transacao). A que ainda estiver aberta (uma leitura em voo) fecha
      // aqui quando alguem pede a subida de versao (ou o deleteDatabase dos
      // testes): sem isto, a subida esperaria por ela para sempre.
      db.onversionchange = () => db.close();
      decidir(ok, db);
    };
    req.onerror = () => decidir(falha, req.error || new DOMException('Falha ao abrir o banco do aparelho', 'UnknownError'));
  });
}

let bancoFalhando = false;    // a ultima abertura falhou nas duas tentativas

async function abrirBanco() {
  try {
    const db = await abrirBancoUmaVez();
    bancoFalhando = false;
    return db;
  } catch (primeira) {
    // Uma segunda vez, logo depois: a falha de um instante (o sistema ocupado
    // ao voltar do segundo plano) nao pode derrubar o recibo.
    await new Promise((ok) => { setTimeout(ok, 250); });
    try {
      const db = await abrirBancoUmaVez();
      bancoFalhando = false;
      return db;
    } catch (segunda) {
      bancoFalhando = true;
      anotarErro('banco', segunda);
      throw segunda;
    }
  }
}

// Os ultimos erros do app, so neste aparelho: sem isto, uma falha em corrida
// de verdade nao deixa rastro nenhum (o botao so "nao funciona"). Vao no texto
// do "Enviar diagnóstico". So a mensagem tecnica do erro: nada do motorista,
// do passageiro ou da corrida.
function anotarErro(onde, erro) {
  try {
    const nome = erro && erro.name ? `${erro.name}: ` : '';
    const texto = `${nome}${(erro && erro.message) || erro || 'erro'}`.slice(0, 180);
    const lista = (Guardado.get('erros_recentes') || []).filter((x) => x && typeof x.msg === 'string');
    // O mesmo erro em seguida (um botao tocado dez vezes) conta, nao enche a lista.
    if (lista[0] && lista[0].msg === texto && lista[0].onde === onde) lista[0] = { ...lista[0], t: new Date().toISOString(), vezes: (lista[0].vezes || 1) + 1 };
    else lista.unshift({ t: new Date().toISOString(), onde: String(onde).slice(0, 40), msg: texto });
    Guardado.set('erros_recentes', lista.slice(0, 15));
  } catch { /* o registro nunca atrapalha o app */ }
}
window.addEventListener('error', (ev) => { anotarErro('erro', ev.error || ev.message); });
window.addEventListener('unhandledrejection', (ev) => { anotarErro('promessa', ev.reason); });

// O banco parou de responder: recarregar a pagina e o que o proprio WebKit
// manda fazer. So quando nao ha nada digitado a perder (o recibo avulso pela
// metade, um lancamento do caixa, o cadastro), e no maximo uma vez por minuto,
// para uma falha que nao passa nao virar um pisca-pisca. Devolve true se vai
// recarregar.
function podeRecarregar() {
  const aVista = (id) => $(id) && !$(id).hidden;
  if (['tela-inicio', 'tela-corrida', 'tela-recibo', 'tela-historico', 'tela-caixa', 'tela-caixa-mes'].some(aVista)) return true;
  // O recibo que veio da corrida se refaz com um toque: os dados estao na corrida guardada.
  return aVista('tela-emitir') && reciboDaCorrida && !!corridaAtual();
}

function recuperarBanco() {
  let ultima = 0;
  try { ultima = Number(sessionStorage.getItem('recarregou_em')) || 0; } catch { /* sem sessionStorage, nao recarrega */ return false; }
  if (Date.now() - ultima < 60000 || !podeRecarregar()) return false;
  try {
    sessionStorage.setItem('recarregou_em', String(Date.now()));
    // Com corrida guardada, a pagina nova volta direto para ela.
    if (corridaAtual()) sessionStorage.setItem('voltar_para_a_corrida', '1');
  } catch { return false; }
  anotarErro('banco', 'pagina recarregada para recuperar o banco do aparelho');
  recarregarPagina();
  return true;
}
// A parte, para o teste trocar: recarregar de verdade acabaria com a sonda.
function recarregarPagina() { window.location.reload(); }

// A pagina foi recarregada para recuperar o banco no meio de uma corrida:
// volta para ela, que e onde o motorista estava. true se voltou.
function retomarDepoisDeRecarregar() {
  let voltar = false;
  try {
    voltar = sessionStorage.getItem('voltar_para_a_corrida') === '1';
    sessionStorage.removeItem('voltar_para_a_corrida');
  } catch { /* sem sessionStorage */ }
  if (!voltar || !corridaAtual()) return false;
  vitrineCheiaNestaAbertura = true;     // os planos em tela cheia nao entram por cima da corrida
  abrirCorrida();
  return true;
}

// Ao voltar do segundo plano, confere se o banco responde ANTES de o motorista
// tocar em qualquer coisa. Se nao responde, recupera.
async function conferirBanco() {
  try {
    const db = await abrirBanco();
    db.close();
    return true;
  } catch {
    recuperarBanco();
    return false;
  }
}

// A transacao de cada operacao, numa conexao que fecha quando ela acaba (bem
// ou mal). Com o ouvinte de versionchange (acima), o navegador deixa de
// recolher a conexao esquecida: sem fechar, cada leitura e gravacao deixava
// uma aberta ate o app morrer — centenas num dia de trabalho, uns 10 KB cada
// no WebView do Android. Fecha no fim, e nao logo depois de criar: o get que
// grava no proprio onsuccess (mudarLancamentos) segue na mesma transacao.
// `opcoes` vai para o navegador como esta (a durabilidade; ver mudarLancamentos).
function transacao(db, lojas, modo, opcoes) {
  let tx;
  try { tx = db.transaction(lojas, modo, opcoes); } catch (e) { db.close(); throw e; }
  const fechar = () => db.close();
  tx.addEventListener('complete', fechar);
  tx.addEventListener('abort', fechar);
  return tx;
}

async function salvarRecibo(recibo) {
  const db = await abrirBanco();
  return new Promise((ok, falha) => {
    const tx = transacao(db, 'recibos', 'readwrite');
    tx.objectStore('recibos').put(recibo);
    tx.oncomplete = () => ok(recibo);
    tx.onerror = () => falha(tx.error);
  });
}

async function todosOsRecibos() {
  const db = await abrirBanco();
  return new Promise((ok, falha) => {
    const req = transacao(db, 'recibos', 'readonly').objectStore('recibos').getAll();
    // Um erro dentro deste ouvinte deixaria a promessa sem resposta para sempre:
    // o registro sem data (nao deveria existir) vai para o fim, sem derrubar a lista.
    req.onsuccess = () => ok((req.result || []).sort((a, b) => String(b.criado_em || '').localeCompare(String(a.criado_em || ''))));
    req.onerror = () => falha(req.error);
  });
}

// Cada recibo leva o dono (id do motorista; o e-mail antes da primeira
// /api/sessao). Dois motoristas no mesmo aparelho: "Sair" nao apaga a fila
// de proposito, e sem o dono a fila de quem saiu subia na conta de quem
// entrou depois, e o historico misturava os dois.
//
// Identidades do motorista atual: o id, o e-mail de agora e os e-mails que
// este aparelho ja viu com o mesmo id (quem trocou o e-mail no site nao
// perde o que emitiu com o antigo). O aparelho guarda os pares (id, e-mail)
// de todo mundo que ja entrou nele: e com isso que um recibo de antes desta
// versao (sem dono, so com o e-mail no retrato do motorista) e reconhecido
// como de outro motorista, e nao adotado por engano.
const IDENTIDADES_VISTAS = 'identidades_vistas';
const vistas = () => (Guardado.get(IDENTIDADES_VISTAS) || []).filter((p) => Array.isArray(p) && p[0] && p[1]);

function registrarIdentidade(id, email) {
  const e = emailLimpo(email);
  if (!id || !e) return;
  const lista = vistas();
  if (lista.some(([i, em]) => String(i) === String(id) && em === e)) return;
  Guardado.set(IDENTIDADES_VISTAS, [...lista, [String(id), e]].slice(-30));
}

function identidades() {
  const id = Guardado.get('motorista_id');
  const email = emailLimpo((Guardado.get('motorista') || {}).email);
  const minhas = [id, email].filter(Boolean).map(String);
  // Pelo id, os e-mails antigos; pelo e-mail (logo apos o login, antes de a
  // sessao chegar), o id — e com ele a corrida e os recibos gravados com o id.
  vistas().forEach(([i, e]) => {
    if ((id && String(i) === String(id)) || (email && e === email)) {
      [String(i), e].forEach((x) => { if (!minhas.includes(x)) minhas.push(x); });
    }
  });
  return minhas;
}

// E-mail que este aparelho ja viu com OUTRO id: recibo antigo com ele e de
// outra pessoa. E-mail que ninguem conhece aqui e, muito provavelmente, um
// e-mail antigo de quem esta na conta.
function emailDeOutro(email) {
  const id = Guardado.get('motorista_id');
  return vistas().some(([i, e]) => e === email && (!id || String(i) !== String(id)));
}

function ehMeu(r) {
  const eu = identidades();
  if (r.dono) return eu.includes(String(r.dono));
  const emitiu = emailLimpo((r.motorista || {}).email);
  if (!emitiu || eu.includes(emitiu)) return true;
  return !emailDeOutro(emitiu);
}

async function listarRecibos() {
  return (await todosOsRecibos()).filter(ehMeu);
}

const pendentes = async () => (await listarRecibos()).filter((r) => r.pendente);

// Recibo sem dono (versao anterior) ou com o e-mail como dono ganha o id do
// motorista assim que ele existe: o id nao muda, o e-mail pode. O recibo
// antigo com e-mail que ninguem neste aparelho conhece fica sem marca: ele
// aparece para quem esta na conta, mas, se o dono de verdade entrar um dia,
// passa para ele. Aproveita para completar o retrato do motorista (nome,
// placa) no recibo emitido antes de a sessao chegar: senao o PDF saia com
// "Placa -" para sempre.
async function marcarDonoDosRecibos() {
  const id = Guardado.get('motorista_id');
  if (!id) return;
  const eu = identidades();
  const perfil = Guardado.get('motorista') || {};
  for (const r of await todosOsRecibos()) {
    if (!ehMeu(r)) continue;
    const emitiu = emailLimpo((r.motorista || {}).email);
    const certo = r.dono ? eu.includes(String(r.dono)) : (!emitiu || eu.includes(emitiu));
    const novo = { ...r };
    if (certo && r.dono !== String(id)) novo.dono = String(id);
    if (certo && perfil.full_name && !(r.motorista || {}).full_name) novo.motorista = { ...perfil };
    if (novo.dono !== r.dono || novo.motorista !== r.motorista) await salvarRecibo(novo);
  }
}

// Usada so na exclusao de conta, e so nos recibos de quem esta excluindo:
// os do outro motorista do mesmo aparelho ficam. "Sair" NAO apaga nada de
// proposito: o logout tambem acontece sozinho quando a sessao morre, e ali
// apagar destruiria a fila de recibos que ainda nao subiram.
async function limparRecibosLocais() {
  const meus = await listarRecibos();
  const db = await abrirBanco();
  return new Promise((ok, falha) => {
    const tx = transacao(db, 'recibos', 'readwrite');
    const loja = tx.objectStore('recibos');
    meus.forEach((r) => loja.delete(r.rid));
    tx.oncomplete = () => ok();
    tx.onerror = () => falha(tx.error);
  });
}

// ── Mapa de ruas do trajeto (app 1.9) ──────────────────────────────────────
//
// O recibo leva o traco do caminho (dados.trajeto). O mapa de ruas com esse
// traco e desenhado no servidor (Geoapify, com dados do OpenStreetMap: imagem
// que pode ser guardada e impressa; a do Google nao pode, pelos termos dele) e
// buscado aqui DEPOIS de o recibo subir:
//   GET /api/trajeto/<rid>/mapa → { jpeg_base64, largura, altura }
// Fica no banco do aparelho, por recibo, e entra na tela do recibo e no PDF.
// Sem ele (sem sinal, recibo ainda na fila, servidor sem o mapa), valem os
// desenhos em vetor: nada trava e nada espera.
const MAPA_CREDITOS = '© OpenStreetMap contributors · © OpenMapTiles · Powered by Geoapify';
const MAPA_BASE64_MAX = 4000000;
const mapasNaMemoria = new Map();     // rid → { rid, base64, largura, altura }: so os ultimos abertos
const buscasDeMapa = new Map();       // rid → o pedido em voo
const tentativasDeMapa = new Map();   // rid → { n, ultimo }: pedidos seguidos e a hora do ultimo
// O pedido que falha nao fica batendo no servidor: 3 seguidos por recibo e uma
// pausa. A pausa acaba sozinha, porque o app do celular fica aberto por dias:
// um limite "por abertura do app" deixaria o recibo sem mapa ate ele ser fechado.
const MAPA_PEDIDOS_SEGUIDOS = 3;
const MAPA_PAUSA_MS = 10 * 60000;
// Com o recibo na tela e o mapa sem chegar, de quanto em quanto pedir de novo.
// (O teste encurta por window.ESPERAS_DO_MAPA_MS.)
const esperasDoMapa = () => window.ESPERAS_DO_MAPA_MS || [5000, 20000];
let mapaEsperado = null;              // { rid, timer, vez, tentar }: o recibo cuja tela espera o mapa
let reciboMostrado = null;            // o ultimo recibo desenhado na tela do recibo

// Cada mapa tem uns 200 KB: a memoria fica com os 4 ultimos, e o banco com todos.
function lembrarMapa(mapa) {
  mapasNaMemoria.delete(mapa.rid);
  mapasNaMemoria.set(mapa.rid, mapa);
  while (mapasNaMemoria.size > 4) mapasNaMemoria.delete(mapasNaMemoria.keys().next().value);
  return mapa;
}

async function guardarMapa(mapa) {
  const db = await abrirBanco();
  await new Promise((ok, falha) => {
    const tx = transacao(db, 'mapas', 'readwrite');
    tx.objectStore('mapas').put({ ...mapa, guardado_em: new Date().toISOString() });
    tx.oncomplete = () => ok();
    tx.onerror = () => falha(tx.error);
    tx.onabort = () => falha(tx.error || new DOMException('Transação abortada', 'AbortError'));
  });
  return lembrarMapa(mapa);
}

// O mapa de um recibo: da memoria ou do banco do aparelho. null se nao esta aqui.
async function lerMapa(rid) {
  if (!rid) return null;
  if (mapasNaMemoria.has(rid)) return mapasNaMemoria.get(rid);
  const db = await abrirBanco();
  const mapa = await new Promise((ok, falha) => {
    const req = transacao(db, 'mapas', 'readonly').objectStore('mapas').get(String(rid));
    req.onsuccess = () => ok(req.result || null);
    req.onerror = () => falha(req.error);
  });
  return mapa && mapa.base64 ? lembrarMapa(mapa) : null;
}

// O que o servidor mandou so entra se for um JPEG de verdade: a imagem vai
// para a tela (dentro de um data:) e para dentro do PDF.
function mapaValido(corpo) {
  const b = corpo && corpo.jpeg_base64;
  if (typeof b !== 'string' || b.length < 200 || b.length > MAPA_BASE64_MAX || !/^[A-Za-z0-9+/]+=*$/.test(b)) return null;
  const lido = dimensoesDoJpeg(b);
  if (!lido || !(lido.largura >= 100 && lido.altura >= 50) || ![1, 3].includes(lido.canais)) return null;
  return { base64: b, largura: lido.largura, altura: lido.altura };
}

function podePedirMapa(rid) {
  const t = tentativasDeMapa.get(rid) || { n: 0, ultimo: 0 };
  if (t.n >= MAPA_PEDIDOS_SEGUIDOS) {
    if (Date.now() - t.ultimo < MAPA_PAUSA_MS) return false;
    t.n = 0;
  }
  t.n++;
  t.ultimo = Date.now();
  tentativasDeMapa.set(rid, t);
  return true;
}

// O que aconteceu com cada pedido de mapa, para o "Enviar diagnostico": o
// motorista ve "o mapa nao apareceu"; aqui fica o porque (sem resposta, 404,
// imagem recusada, banco do aparelho). So o fim do codigo do recibo e o motivo.
function anotarMapa(rid, resultado) {
  try {
    const lista = (Guardado.get('mapa_pedidos') || []).filter((x) => x && typeof x.r === 'string');
    lista.unshift({ t: new Date().toISOString(), rid: String(rid).slice(-6), r: String(resultado).slice(0, 120) });
    Guardado.set('mapa_pedidos', lista.slice(0, 12));
  } catch { /* o registro nunca atrapalha o app */ }
}

// Pede o mapa ao servidor e guarda. Nunca rejeita. null sem trajeto, sem
// sessao, com o recibo ainda na fila ou recusado, ou se o servidor nao tem o
// mapa (404: sem a chave do mapa, fora do prazo, recibo de outro motorista).
// Chegando, o mapa vai para a tela na hora, se ela mostra este recibo, venha o
// pedido de onde vier (a fila, a tela, o PDF). Se o banco do aparelho nao
// guardar, o mapa vale do mesmo jeito nesta abertura do app.
function buscarMapa(recibo) {
  const rid = recibo && recibo.rid;
  if (!rid || !recibo.dados || !recibo.dados.trajeto || recibo.pendente || recibo.recusado || !token()) return Promise.resolve(null);
  if (buscasDeMapa.has(rid)) return buscasDeMapa.get(rid);
  if (!podePedirMapa(rid)) return Promise.resolve(null);
  const busca = (async () => {
    let resultado = 'chegou';
    try {
      const resp = await api(`/api/trajeto/${rid}/mapa`);
      if (!resp.ok) { resultado = `o servidor respondeu ${resp.status}`; return null; }
      const valido = mapaValido(await resp.json());
      if (!valido) { resultado = 'a resposta não é um mapa'; return null; }
      const mapa = lembrarMapa({ rid, ...valido });
      try {
        await guardarMapa(mapa);
      } catch (e) {
        resultado = `chegou, mas o aparelho não guardou (${(e && e.name) || 'erro'})`;
        anotarErro('mapa-guardar', e);
      }
      mostrarMapaNoReciboAberto(rid);
      return mapa;
    } catch (e) {
      resultado = `sem resposta (${(e && e.name) || 'erro'}: ${String((e && e.message) || e).slice(0, 60)})`;
      return null;
    } finally {
      anotarMapa(rid, resultado);
    }
  })().finally(() => buscasDeMapa.delete(rid));
  buscasDeMapa.set(rid, busca);
  return busca;
}

const reciboNaTela = (rid) => !!rid && $('recibo').dataset.rid === rid && !$('tela-recibo').hidden;

// O mapa chegou: se a tela mostra este recibo, desenha de novo, com o recibo
// como esta agora no aparelho (ele pode ter acabado de subir).
async function mostrarMapaNoReciboAberto(rid) {
  try {
    if (!reciboNaTela(rid) || !mapasNaMemoria.has(rid)) return;
    let recibo = null;
    try { recibo = (await listarRecibos()).find((r) => r.rid === rid) || null; } catch (e) { anotarErro('mapa-tela', e); }
    if (!recibo && reciboMostrado && reciboMostrado.rid === rid) recibo = reciboMostrado;
    if (recibo && reciboNaTela(rid)) mostrarRecibo(recibo);
  } catch (e) { anotarErro('mapa-tela', e); }
}

// A tela do recibo fica de olho no mapa enquanto ele nao chega. O primeiro
// pedido pode falhar (o sinal caiu um instante na chegada, o servidor ainda
// desenhando, o recibo ainda na fila): a tela pede de novo sozinha, e de novo
// quando o app volta do segundo plano ou o sinal volta. Antes, o pedido saia
// uma vez so, e o recibo ficava no desenho simples ate ser reaberto.
function acompanharMapa(rid) {
  if (mapaEsperado && mapaEsperado.rid === rid) {
    // Ja esta de olho neste, e a tela foi redesenhada (o recibo subiu, por
    // exemplo): tenta agora, sem esperar o relogio. A espera interrompida nao
    // conta: se esta tentativa falhar, a proxima vem no mesmo prazo curto.
    if (mapaEsperado.timer) {
      clearTimeout(mapaEsperado.timer);
      mapaEsperado.timer = null;
      mapaEsperado.vez = Math.max(0, mapaEsperado.vez - 1);
      mapaEsperado.tentar();
    }
    return;
  }
  if (mapaEsperado) clearTimeout(mapaEsperado.timer);
  const esta = { rid, timer: null, vez: 0, tentar: null };
  mapaEsperado = esta;
  const fim = () => { if (mapaEsperado === esta) mapaEsperado = null; };
  esta.tentar = async () => {
    let mapa = null;
    try {
      const recibo = (await listarRecibos()).find((r) => r.rid === rid) || null;
      if (mapaEsperado !== esta) return;
      if (!recibo || !(recibo.dados || {}).trajeto || !reciboNaTela(rid)) { fim(); return; }
      mapa = await lerMapa(rid);
      if (mapa) { fim(); if (reciboNaTela(rid)) mostrarRecibo(recibo); return; }
      mapa = await buscarMapa(recibo);     // chegando, o proprio buscarMapa redesenha
    } catch (e) { anotarErro('mapa-tela', e); }
    if (mapaEsperado !== esta) return;
    const esperas = esperasDoMapa();
    if (mapa || !reciboNaTela(rid) || esta.vez >= esperas.length) { fim(); return; }
    esta.timer = setTimeout(() => { esta.timer = null; esta.tentar(); }, esperas[esta.vez++]);
  };
  esta.tentar();
}

// O app voltou do segundo plano, ou o sinal voltou, com um recibo na tela
// ainda sem o mapa: e hora de pedir de novo.
function acompanharMapaDoReciboAberto() {
  const rid = $('recibo').dataset.rid;
  if (reciboNaTela(rid) && !mapasNaMemoria.has(rid)) acompanharMapa(rid);
}

// O mapa para o PDF: o guardado, ou uma busca curta (o passageiro esta
// esperando o recibo). Sem ele, o PDF sai com o traco em vetor.
async function mapaParaOPdf(recibo) {
  if (!recibo || !recibo.dados || !recibo.dados.trajeto) return null;
  try {
    return (await lerMapa(recibo.rid))
      || (await Promise.race([buscarMapa(recibo), new Promise((ok) => { setTimeout(() => ok(null), 4000); })]));
  } catch { return null; }
}

// Mapa de recibo que nao esta mais no aparelho nao fica ocupando espaco.
async function apagarMapasSemRecibo() {
  const rids = new Set((await todosOsRecibos()).map((r) => r.rid));
  const db = await abrirBanco();
  const sobras = await new Promise((ok, falha) => {
    const req = transacao(db, 'mapas', 'readonly').objectStore('mapas').getAllKeys();
    req.onsuccess = () => ok((req.result || []).filter((rid) => !rids.has(rid)));
    req.onerror = () => falha(req.error);
  });
  if (!sobras.length) return;
  const db2 = await abrirBanco();
  await new Promise((ok, falha) => {
    const tx = transacao(db2, 'mapas', 'readwrite');
    sobras.forEach((rid) => tx.objectStore('mapas').delete(rid));
    tx.oncomplete = () => ok();
    tx.onerror = () => falha(tx.error);
  });
  sobras.forEach((rid) => mapasNaMemoria.delete(rid));
}

// ── Logo do motorista no recibo (app 1.9) ──────────────────────────────────
//
// So no Pro, e so depois de a equipe aprovar a imagem (o servidor decide; ver
// /api/logo). A regra do app e a mesma dos recibos: funciona sem sinal.
//   * O JPEG do logo aprovado fica guardado no aparelho, por id e por dono.
//   * O recibo guarda o `logo_id` na EMISSAO (logo aprovado + Pro naquela
//     hora) e o manda ao servidor: a pagina online sai igual ao PDF que o
//     passageiro ja recebeu, mesmo que o Pro acabe ou o logo mude depois.
//   * Nenhum logo usado por recibo deste aparelho e apagado; os outros somem
//     no "Sair" e quando o logo muda.
// `logo_atual` ({id, dono}) e o logo que sai nos recibos novos, pelo que a
// ultima sessao disse; `logo_estado` e a resposta do /api/logo (sem a
// imagem), para a tela "Meus dados" desenhar o bloco tambem sem sinal.
const logosNaMemoria = new Map();   // id → { id, dono, largura, altura, base64 }

async function guardarLogo(logo) {
  const db = await abrirBanco();
  await new Promise((ok, falha) => {
    const tx = transacao(db, 'logos', 'readwrite');
    tx.objectStore('logos').put({ ...logo, guardado_em: new Date().toISOString() });
    tx.oncomplete = () => ok();
    tx.onerror = () => falha(tx.error);
    tx.onabort = () => falha(abortadaDoLogo(tx));
  });
  logosNaMemoria.set(logo.id, logo);
  return logo;
}
const abortadaDoLogo = (tx) => tx.error || new DOMException('Transação abortada', 'AbortError');

async function todosOsLogos() {
  const db = await abrirBanco();
  return new Promise((ok, falha) => {
    const req = transacao(db, 'logos', 'readonly').objectStore('logos').getAll();
    req.onsuccess = () => ok(req.result || []);
    req.onerror = () => falha(req.error);
  });
}

// O logo de um id: da memoria, ou do banco do aparelho (e ai fica na memoria,
// para a tela do recibo desenhar sem esperar). null se nao esta no aparelho.
async function lerLogo(id) {
  if (!id) return null;
  if (logosNaMemoria.has(id)) return logosNaMemoria.get(id);
  const db = await abrirBanco();
  const logo = await new Promise((ok, falha) => {
    const req = transacao(db, 'logos', 'readonly').objectStore('logos').get(String(id));
    req.onsuccess = () => ok(req.result || null);
    req.onerror = () => falha(req.error);
  });
  if (logo && logo.base64) logosNaMemoria.set(logo.id, logo);
  return logo && logo.base64 ? logo : null;
}

async function apagarLogos(ids) {
  if (!ids.length) return;
  const db = await abrirBanco();
  await new Promise((ok, falha) => {
    const tx = transacao(db, 'logos', 'readwrite');
    ids.forEach((id) => tx.objectStore('logos').delete(id));
    tx.oncomplete = () => ok();
    tx.onerror = () => falha(tx.error);
  });
  ids.forEach((id) => logosNaMemoria.delete(id));
}

// Fica o logo que sai nos recibos novos de quem esta na conta e todo logo que
// algum recibo do aparelho usa (de qualquer motorista: a fila de quem saiu
// continua aqui, e o PDF dela e refeito na hora de compartilhar).
async function apagarLogosSemUso() {
  const usados = new Set((await todosOsRecibos()).map((r) => r.dados && r.dados.logo_id).filter(Boolean));
  const atual = Guardado.get('logo_atual');
  if (atual && atual.id) usados.add(String(atual.id));
  await apagarLogos((await todosOsLogos()).map((l) => l.id).filter((id) => !usados.has(id)));
}

// Ao abrir o app, os logos guardados vao para a memoria: o historico e a tela
// do recibo ja desenham com eles, sem piscar a marca do Recibo Taxi antes.
todosOsLogos().then((logos) => logos.forEach((l) => { if (l && l.base64) logosNaMemoria.set(l.id, l); })).catch(() => {});

// O logo que o recibo levou na emissao, se a imagem esta na memoria. A tela
// do recibo e desenhada de uma vez (sem esperar o banco): quando a imagem
// ainda nao foi lida, mostrarRecibo busca e redesenha.
const logoDoRecibo = (recibo) => logosNaMemoria.get(String((recibo.dados || {}).logo_id || '')) || null;

// Qual logo vai no recibo que esta sendo emitido AGORA: o aprovado, se o
// motorista esta no Pro e a imagem esta no aparelho (sem ela o PDF sairia sem
// logo, e a pagina tem de sair igual ao PDF). '' quando nao ha. Nunca falha:
// roda dentro da emissao, com o passageiro esperando.
async function logoParaEmitir() {
  try {
    const atual = Guardado.get('logo_atual');
    if (!atual || !atual.id || String(atual.dono) !== String(donoAtual()) || !ehPro()) return '';
    const logo = await lerLogo(String(atual.id));
    return logo ? String(atual.id) : '';
  } catch { return ''; }
}

// O estado do logo de quem esta na conta, como o /api/logo devolveu da ultima
// vez; null se nunca veio (ou e de outro motorista).
function estadoDoLogo() {
  const e = Guardado.get('logo_estado');
  return e && String(e.dono) === String(donoAtual()) ? e : null;
}

// Guarda o que o servidor disse do logo: a imagem do aprovado vai para o
// banco do aparelho, o resto (sem a imagem) para a tela "Meus dados".
async function receberEstadoDoLogo(corpo) {
  if (!corpo || typeof corpo !== 'object' || !('disponivel' in corpo)) return;
  const dono = String(donoAtual());
  const atual = corpo.atual && corpo.atual.id ? corpo.atual : null;
  if (atual && atual.jpeg_base64) {
    try {
      await guardarLogo({ id: String(atual.id), dono, largura: atual.largura, altura: atual.altura, base64: atual.jpeg_base64 });
    } catch { /* aparelho sem espaco: o recibo sai com a marca do Recibo Taxi */ }
  }
  const semImagem = atual ? { id: String(atual.id), largura: atual.largura, altura: atual.altura } : null;
  Guardado.set('logo_estado', {
    disponivel: !!corpo.disponivel, pode_enviar: !!corpo.pode_enviar, sai_nos_recibos: !!corpo.sai_nos_recibos,
    atual: semImagem,
    pendente: corpo.pendente && corpo.pendente.id ? { id: String(corpo.pendente.id) } : null,
    recusado: corpo.recusado ? { motivo: String(corpo.recusado.motivo || '') } : null,
    dono,
  });
  if (semImagem && corpo.sai_nos_recibos) Guardado.set('logo_atual', { id: semImagem.id, dono });
  else Guardado.del('logo_atual');
  const previa = Guardado.get('logo_previa');
  if (previa && (!corpo.pendente || String(corpo.pendente.id) !== String(previa.id))) Guardado.del('logo_previa');
  try { await apagarLogosSemUso(); } catch { /* fica para a proxima */ }
}

// Busca o estado do logo (e a imagem do aprovado, se ainda nao esta no
// aparelho). null sem sinal, com o servidor fora do ar ou se a sessao mudou.
async function buscarLogo() {
  const geracao = geracaoDaSessao;
  try {
    const atual = (estadoDoLogo() || {}).atual || Guardado.get('logo_atual');
    const temImagem = atual && atual.id ? !!(await lerLogo(String(atual.id))) : false;
    let resp = await api('/api/logo' + (temImagem ? '?imagem=0' : ''));
    if (geracao !== geracaoDaSessao || !resp.ok) return null;
    let corpo = await resp.json();
    // Pediu sem a imagem e o logo aprovado e outro: busca de novo, com ela.
    if (temImagem && corpo.atual && String(corpo.atual.id) !== String(atual.id)) {
      resp = await api('/api/logo');
      if (geracao !== geracaoDaSessao || !resp.ok) return null;
      corpo = await resp.json();
    }
    if (geracao !== geracaoDaSessao) return null;
    await receberEstadoDoLogo(corpo);
    return corpo;
  } catch { return null; }
}

// A cada /api/sessao: o logo que sai nos recibos novos e o que ela diz. Sem
// a chave `logo` (servidor anterior a esta versao), nada muda.
function acompanharLogoDaSessao(s) {
  if (!s || !('logo' in s)) return;
  if (s.logo && s.logo.id) {
    const id = String(s.logo.id);
    Guardado.set('logo_atual', { id, dono: String(s.id) });
    // A imagem so e buscada quando ainda nao esta no aparelho.
    lerLogo(id).then((tem) => { if (!tem) return buscarLogo(); return null; }).catch(() => {});
  } else {
    Guardado.del('logo_atual');
  }
}

// ── Caixa: lançamentos no aparelho ─────────────────────────────────────────
//
// Receitas e despesas do motorista (app 1.8). As contas sao do caixa.js; aqui
// fica o que e guardado, de quem e e como sobe. A regra e a dos recibos: o
// lancamento nasce e vive no aparelho, e a copia no servidor vem depois
// (POST /api/lancamentos), sem duplicar: o servidor guarda por id e so troca
// a copia pela versao maior. As telas usam:
//   listarLancamentos, buscarLancamento, criarLancamento, editarLancamento,
//   apagarLancamento, lancarCorridaNoCaixa, completarCaixaComRecibos,
//   metaDoDia / guardarMetaDoDia / removerMetaDoDia e ehPro.

async function todosOsLancamentos() {
  const db = await abrirBanco();
  return new Promise((ok, falha) => {
    const req = transacao(db, 'lancamentos', 'readonly').objectStore('lancamentos').getAll();
    req.onsuccess = () => ok(req.result);
    req.onerror = () => falha(req.error);
  });
}

// Mesmo criterio dos recibos (identidades): em aparelho dividido, o segundo
// motorista nao ve nem envia o caixa do primeiro. Todo lancamento nasce com
// dono; sem dono, nao e de ninguem.
const ehMeuLancamento = (l) => !!(l && l.dono) && identidades().includes(String(l.dono));

// Os meus, inclusive os apagados (o envio precisa deles; os resumos e o
// Caixa.doDia os ignoram). As identidades sao lidas uma vez: o mes de um
// motorista tem centenas de lancamentos.
async function listarLancamentos() {
  const eu = identidades();
  return (await todosOsLancamentos()).filter((l) => !!(l && l.dono) && eu.includes(String(l.dono)));
}

async function buscarLancamento(id) {
  const db = await abrirBanco();
  const l = await new Promise((ok, falha) => {
    const req = transacao(db, 'lancamentos', 'readonly').objectStore('lancamentos').get(String(id));
    req.onsuccess = () => ok(req.result || null);
    req.onerror = () => falha(req.error);
  });
  return ehMeuLancamento(l) ? l : null;
}

// O abort tambem e falha: no Android sem espaco, o put da certo e o commit
// falha so com "abort" (QuotaExceededError), sem nenhum "error". Sem ouvir o
// abort, a promessa nunca acabava, e o Salvar e o "Só lançar no caixa"
// ficavam travados, sem a frase de erro, ate o motorista fechar o app.
const abortada = (tx) => tx.error || new DOMException('Transação abortada', 'AbortError');

async function salvarLancamento(l) {
  const db = await abrirBanco();
  return new Promise((ok, falha) => {
    const tx = transacao(db, 'lancamentos', 'readwrite');
    tx.objectStore('lancamentos').put(l);
    tx.oncomplete = () => ok(l);
    tx.onerror = () => falha(tx.error);
    tx.onabort = () => falha(abortada(tx));
  });
}

// Le e grava na mesma transacao: o que o envio ou uma edicao gravou no meio
// nao se perde, porque nada entra entre a leitura e a escrita (o envio que
// termina enquanto o motorista edita nao marca a versao nova como enviada).
// `muda(atual, id)` devolve o lancamento novo, ou null para deixar como esta.
// Sem await la dentro: a transacao do IndexedDB fecha sozinha quando fica sem
// pedido pendente, e uma promessa no meio a encontraria fechada.
// `duravel`: o "complete" so chega com a gravacao ja no disco, e nao so
// entregue ao sistema. E a marca de em voo do envio do caixa, que tem de
// sobreviver ao celular que desliga logo depois do POST. Navegador que nao
// conhece a opcao a ignora.
async function mudarLancamentos(ids, muda, { duravel = false } = {}) {
  const db = await abrirBanco();
  return new Promise((ok, falha) => {
    const tx = transacao(db, 'lancamentos', 'readwrite', duravel ? { durability: 'strict' } : undefined);
    const loja = tx.objectStore('lancamentos');
    const gravados = [];
    for (const id of ids) {
      const req = loja.get(id);
      req.onsuccess = () => {
        const novo = muda(req.result || null, id);
        if (novo) { loja.put(novo); gravados.push(novo); }
      };
    }
    tx.oncomplete = () => ok(gravados);
    tx.onerror = () => falha(tx.error);
    tx.onabort = () => falha(abortada(tx));
  });
}

// A tela recebe o codigo do servidor (valor_invalido, data_invalida...) para
// dizer o que corrigir: o lancamento que ele recusaria nem e guardado.
const erroDoCaixa = (codigo) => Object.assign(new Error(codigo), { codigo });

// Lancamento a mao ("+ Lançamento") ou da corrida sem recibo.
// Campos: tipo, categoria, centavos, data, hora, forma, obs, litros (e, da
// corrida, origem, km e rota). Devolve o que foi guardado.
async function criarLancamento(campos = {}) {
  const dono = donoAtual();
  if (!dono) throw erroDoCaixa('sem_sessao');
  // O lancamento de recibo so nasce do recibo (lancarReciboNoCaixa): e la que
  // o id r-<rid> amarra os dois.
  const origem = campos.origem === 'corrida' ? 'corrida' : 'manual';
  const l = Caixa.novoLancamento({ ...campos, origem, rid: null },
    { id: novoIdDeLancamento(), dono, moeda: moedaAtual().codigo });
  const erro = Caixa.erroDoLancamento(l);
  if (erro) throw erroDoCaixa(erro);
  await salvarLancamento(l);
  agendarEnvioDoCaixa();
  return l;
}

// Editar sobe a versao e devolve o lancamento a fila: o servidor troca a
// copia pela versao maior. Null se nao existe, e de outro ou ja foi apagado.
async function editarLancamento(id, mudancas = {}) {
  let erro = '';
  const [salvo] = await mudarLancamentos([String(id)], (atual) => {
    if (!ehMeuLancamento(atual) || atual.apagado) return null;
    const novo = Caixa.editado(atual, mudancas);
    erro = Caixa.erroDoLancamento(novo);
    return erro ? null : novo;
  });
  if (erro) throw erroDoCaixa(erro);
  if (salvo) agendarEnvioDoCaixa();
  return salvo || null;
}

// Fica guardado como apagado (o tumulo): e ele que impede o recibo de voltar
// ao caixa na proxima abertura. So vai a fila, para avisar o servidor, quando o
// servidor pode ter uma copia (ver Caixa.apagado): o que com certeza nunca
// chegou la e apagado so aqui, e nada dele sobe.
async function apagarLancamento(id) {
  const [salvo] = await mudarLancamentos([String(id)], (atual) => (
    ehMeuLancamento(atual) && !atual.apagado ? Caixa.apagado(atual) : null));
  if (salvo && salvo.pendente) agendarEnvioDoCaixa();
  return salvo || null;
}

// O recibo emitido entra sozinho como receita (r-<rid>). Nao recria o que ja
// existe, nem o apagado: o motorista tirou do caixa, e o recibo continua valendo.
async function lancarReciboNoCaixa(recibo) {
  const l = Caixa.lancamentoDoRecibo(recibo, { decimalDe: decimalDoValor, moedaPadrao: moedaAtual().codigo });
  if (!l || !l.dono) return null;
  const [criado] = await mudarLancamentos([l.id], (atual) => (atual ? null : l));
  if (criado) agendarEnvioDoCaixa();
  return criado || null;
}

// Os recibos que o caixa ainda nao tem viram receitas: os de antes da 1.8 e
// os recusados por cota (a corrida aconteceu e o dinheiro entrou). Roda a cada
// abertura do app e ao abrir o Caixa; o que ja existe, apagado ou nao, fica.
// Recibo sem dono fica de fora: e o antigo com um e-mail que este aparelho nao
// conhece (ver marcarDonoDosRecibos), que pode ser de outro motorista, e a
// receita teria de escolher um dono para sempre. Quando o dono de verdade
// entrar, o recibo ganha a marca e a receita vem para ele.
async function completarCaixaComRecibos() {
  const moeda = moedaAtual().codigo;
  const faltam = new Map();
  for (const r of await listarRecibos()) {
    if (!r.dono) continue;
    const l = Caixa.lancamentoDoRecibo(r, { decimalDe: decimalDoValor, moedaPadrao: moeda });
    if (l) faltam.set(l.id, l);
  }
  if (!faltam.size) return 0;
  const criados = await mudarLancamentos([...faltam.keys()], (atual, id) => (atual ? null : faltam.get(id)));
  if (criados.length) agendarEnvioDoCaixa();
  return criados.length;
}

// "Só lançar no caixa", no fim da corrida: a receita sem recibo, com a data e
// a hora da saida. Quem chama confere o valor (motivoValorInvalido) e apaga a
// corrida depois.
async function lancarCorridaNoCaixa(c, { centavos, forma = '' } = {}) {
  const campos = Caixa.camposDaCorrida(c, { centavos, forma });
  if (!campos) throw erroDoCaixa('corrida_invalida');
  return criarLancamento(campos);
}

// Lancamento feito antes da primeira /api/sessao leva o e-mail como dono;
// quando o id chega, passa a levar o id (o e-mail muda, o id nao). Mesma
// regra dos recibos. O dono nao vai ao servidor: a versao nao muda.
async function marcarDonoDosLancamentos() {
  const id = Guardado.get('motorista_id');
  if (!id) return;
  const trocar = (await listarLancamentos()).filter((l) => l.dono !== String(id)).map((l) => l.id);
  if (!trocar.length) return;
  const eu = identidades();
  await mudarLancamentos(trocar, (atual) => (
    atual && eu.includes(String(atual.dono)) && atual.dono !== String(id) ? { ...atual, dono: String(id) } : null));
}

// So na exclusao da conta, e so os de quem esta excluindo (o outro motorista
// do aparelho fica com os dele). "Sair" nao apaga nada, pelo mesmo motivo dos
// recibos: o logout tambem acontece sozinho, e o caixa por subir se perderia.
async function limparLancamentosLocais() {
  const meus = await listarLancamentos();
  const db = await abrirBanco();
  await new Promise((ok, falha) => {
    const tx = transacao(db, 'lancamentos', 'readwrite');
    const loja = tx.objectStore('lancamentos');
    meus.forEach((l) => loja.delete(l.id));
    tx.oncomplete = () => ok();
    tx.onerror = () => falha(tx.error);
    tx.onabort = () => falha(abortada(tx));
  });
  removerMetaDoDia();
}

// Meta do dia (do liquido), em centavos: so neste aparelho e por motorista.
// Procura em todas as identidades dele: a meta posta antes de a sessao chegar
// ficou com o e-mail como dono.
const chaveDaMeta = (dono) => `caixa_meta:${dono}`;

function metaDoDia() {
  for (const quem of [donoAtual(), ...identidades()]) {
    const meta = quem ? Guardado.get(chaveDaMeta(quem)) : null;
    if (Number.isInteger(meta) && meta > 0) return meta;
  }
  return null;
}

function guardarMetaDoDia(centavos) {
  const dono = donoAtual();
  if (!dono || !Number.isInteger(centavos) || centavos < 1) return false;
  removerMetaDoDia();
  Guardado.set(chaveDaMeta(dono), centavos);
  return true;
}

function removerMetaDoDia() {
  new Set([donoAtual(), ...identidades()].filter(Boolean)).forEach((quem) => Guardado.del(chaveDaMeta(quem)));
}

// ── Identificador ──────────────────────────────────────────────────────────
function novoRid() {
  // 14 dígitos hex = 2^56. Gerado aqui, não no servidor: é o que permite
  // emitir sem rede e reenviar sem risco de duplicar.
  const bytes = new Uint8Array(7);
  crypto.getRandomValues(bytes);
  return [...bytes].map((b) => b.toString(16).padStart(2, '0')).join('').toUpperCase();
}

// Lancamento do caixa: "l-" e 16 hex, nascido aqui pelo mesmo motivo do rid
// (lancar sem sinal e reenviar sem duplicar). O de um recibo e "r-" e o rid:
// um recibo, uma receita, por mais que o caixa seja completado de novo.
function novoIdDeLancamento() {
  const bytes = new Uint8Array(8);
  crypto.getRandomValues(bytes);
  return 'l-' + [...bytes].map((b) => b.toString(16).padStart(2, '0')).join('');
}

// ── Rede ───────────────────────────────────────────────────────────────────
const token = () => Guardado.get('access_token');
const tokenRenovacao = () => Guardado.get('refresh_token');

// O access token do Supabase vale uma hora. Antes disso nao havia renovacao:
// passada a hora, o 401 fazia a fila desistir sem avisar, o motorista seguia
// emitindo recibo que nunca subia, e o passageiro recebia link que nunca ia
// funcionar. So o botao "Sair", manual, destravava.
let renovando = null;      // uma renovacao por vez, mesmo com varios 401 juntos

// Geracao da sessao: sobe a cada "Sair" e a cada login. Resposta de uma
// chamada que comecou numa geracao anterior nao vale mais: a renovacao de A
// que chega depois de A sair (e de B entrar) nao pode regravar os tokens de A
// por cima dos de B, e a passada da fila de A nao pode seguir com o token de
// B. Sem isto, "Sair" durante uma renovacao em voo nao saia.
let geracaoDaSessao = 0;
const novaGeracaoDaSessao = () => { geracaoDaSessao++; };

// Tres respostas, e nao duas: 'renovada', 'morta' (o servidor recusou o
// refresh token: 401) e 'indisponivel' (rede caida, 429, 5xx, bloqueio de
// borda). Antes, qualquer falha valia "morta", e um Supabase fora do ar por
// um minuto derrubava a sessao de todo mundo — com a fila de recibos presa
// atras do login. Sessao so morre quando o servidor diz que morreu, e so o
// 401 diz isso (a rota nunca devolve 403; um 403 e o firewall da borda).
async function renovarSessao() {
  if (!tokenRenovacao()) return 'morta';
  if (!renovando) {
    renovando = (async () => {
      const geracao = geracaoDaSessao;
      const usado = tokenRenovacao();
      const pedir = () => fetch(API + '/api/refresh', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: usado }),
      });
      try {
        let resp;
        try {
          resp = await pedir();
        } catch {
          // A resposta pode ter se perdido DEPOIS de o servidor girar o
          // refresh token; o Supabase aceita o anterior por uns 10 s e devolve
          // a mesma sessao nova. Uma repeticao imediata aproveita essa janela;
          // sem ela, a proxima renovacao seria recusada e a sessao cairia.
          await new Promise((ok) => setTimeout(ok, 1000));
          resp = await pedir();
        }
        if (geracao !== geracaoDaSessao) return 'indisponivel';   // a sessao ja e outra
        if (resp.status === 401) return 'morta';
        if (!resp.ok) return 'indisponivel';
        const t = await resp.json();
        if (!t.access_token || !t.refresh_token) return 'indisponivel';
        if (geracao !== geracaoDaSessao || tokenRenovacao() !== usado) return 'indisponivel';
        Guardado.set('access_token', t.access_token);
        Guardado.set('refresh_token', t.refresh_token);
        return 'renovada';
      } catch {
        return 'indisponivel';   // sem rede nao e sessao invalida; tenta de novo depois
      } finally {
        renovando = null;
      }
    })();
  }
  return renovando;
}

// Resposta inventada para "nao deu para renovar agora": quem chamou ve um
// 503, igual ao que o servidor manda quando o login esta fora do ar, e nao
// o 401 que o faria encerrar a sessao.
const respostaIndisponivel = () => new Response(JSON.stringify({ erro: 'indisponivel' }),
  { status: 503, headers: { 'Content-Type': 'application/json' } });

async function api(caminho, opcoes = {}) {
  const enviar = () => fetch(API + caminho, {
    ...opcoes,
    headers: {
      'Content-Type': 'application/json',
      ...(token() ? { Authorization: `Bearer ${token()}` } : {}),
      ...(opcoes.headers || {}),
    },
  });
  const geracao = geracaoDaSessao;
  let resp = await enviar();
  // Resposta de uma sessao que ja acabou ("Sair" ou outro login enquanto o
  // pedido viajava): nao e deste motorista. Vale "indisponivel" para quem
  // chamou — nunca um 401 (derrubaria a sessao nova) nem uma renovacao e
  // repeticao com o token do motorista seguinte (gravaria o recibo de um na
  // conta do outro).
  if (geracao !== geracaoDaSessao) return respostaIndisponivel();
  // 401 quase sempre e so token vencido. Renova por baixo e repete uma vez.
  if (resp.status === 401 && caminho !== '/api/refresh' && tokenRenovacao()) {
    const renovacao = await renovarSessao();
    if (geracao !== geracaoDaSessao) return respostaIndisponivel();
    if (renovacao === 'renovada') resp = await enviar();
    else if (renovacao === 'indisponivel') resp = respostaIndisponivel();
  }
  return resp;
}

// A tela de assinatura aberta pela recusa por limite fecha de volta no recibo
// (ver btn-fechar-pro).
let voltarDaAssinaturaParaRecibo = false;
// Sobe a cada /api/sessao que grava a contagem do mes (ver sincronizar).
let contagensDoServidor = 0;

// Passada que parou por servidor fora do ar, 429 ou rede caida: tenta de novo
// sozinha, em 30 s, depois 1 min, 2, ate 5 min, enquanto houver fila. Sem
// isto a fila ficava parada com sinal cheio ate outro evento (emitir de novo,
// mudar de rede, reabrir o app), e o passageiro abria o QR num 404.
let tentativasAdiadas = 0;
let sincronizacaoAgendada = null;

function reagendarSincronizacao() {
  if (sincronizacaoAgendada) return;
  const atraso = Math.min(30e3 * 2 ** tentativasAdiadas, 5 * 60e3);
  tentativasAdiadas++;
  sincronizacaoAgendada = setTimeout(async () => {
    sincronizacaoAgendada = null;
    await sincronizar();
    atualizarAvisoFila();
    redesenharReciboAberto();
  }, atraso);
}

// `semTelaDoPro`: a passada que o Salvar de Meus dados dispara nao abre a
// tela do Pro por cima do formulario num 402; o recibo fica recusado e o
// aviso do Salvar conta quantos ficaram sem cota. `contador.semCota` sobe a
// cada 402, na hora: o Salvar le o numero mesmo com a passada ainda andando.
async function sincronizar({ semTelaDoPro = false, contador = null } = {}) {
  if (!(await temRede()) || !token()) {
    return { enviados: 0, restantes: (await pendentes()).length, semCota: 0 };
  }

  const geracao = geracaoDaSessao;   // a passada e desta sessao; outra, para
  let enviados = 0;
  let semCota = 0;                   // recusados por limite nesta passada
  let avisouLimite = false;
  let adiada = false;
  // Do mais antigo para o mais novo: se a cota do mes acabar no meio da fila,
  // quem fica de fora e o recibo mais recente, nao o que o passageiro ja
  // espera desde antes. Aconteceu ao contrario num teste: o ultimo emitido
  // subiu e o anterior ficou recusado.
  for (const recibo of (await pendentes()).reverse()) {
    // "Sair" (e outro login) no meio da passada: o resto da fila e de quem
    // saiu e subiria com o token de quem entrou. Para aqui; a fila fica.
    if (geracao !== geracaoDaSessao) break;
    try {
      const contagemAntes = contagensDoServidor;
      const resp = await api('/api/recibos', {
        method: 'POST',
        body: JSON.stringify(recibo.dados),
      });
      if (geracao !== geracaoDaSessao) break;
      if (resp.status === 201 || resp.status === 200) {
        // 200 = o servidor já tinha este rid. Reenvio, não recibo novo.
        const corpo = await resp.json();
        await salvarRecibo({ ...recibo, pendente: false, url: corpo.url });
        enviados++;
        // O mapa de ruas do trajeto so existe no servidor depois de o recibo
        // subir. Busca sem esperar (a fila segue); chegando, o buscarMapa
        // redesenha a tela do recibo, se e a dele.
        if (recibo.dados.trajeto) {
          buscarMapa({ ...recibo, pendente: false }).catch(() => {});
        }
        // 201 = recibo novo, que conta no mes do plano Gratis. O numero
        // guardado (o do menu e o da vitrine) acompanha sem esperar a proxima
        // sessao; quando ela chega, vale o numero do servidor. Se uma sessao
        // gravou a contagem enquanto este envio andava, ela pode ja incluir
        // este recibo: nao soma (contar a menos se corrige na proxima sessao;
        // contar duas vezes mostraria limite que nao existe).
        if (resp.status === 201 && Guardado.get('limite') != null && contagensDoServidor === contagemAntes) {
          Guardado.set('usados', usadosDoMes() + 1);
          Guardado.set('usados_mes', mesDaCota());
        }
      } else if (resp.status === 402) {
        // Cota do mês acabou: marca e segue para o proximo, que o servidor
        // decide (um reenvio de rid ja gravado sobe mesmo sem cota). A tela do
        // Pro abre uma vez por passada, nao uma por recibo.
        const corpo = await resp.json().catch(() => ({}));
        await salvarRecibo({ ...recibo, pendente: false, recusado: 'limite_mensal' });
        semCota++;
        if (contador) contador.semCota++;
        // O limite vem na resposta: quem acabou de perder o Pro ainda tinha
        // "ilimitado" guardado, e a frase saia sem numero.
        const limite = corpo.limite ?? Guardado.get('limite') ?? '';
        // Quem acabou de pagar na loja (proPelaLoja) espera o servidor saber:
        // reabrir a tela do Pro em cima do pagamento seria cobrar de novo.
        if (!avisouLimite && !semTelaDoPro && !proPelaLoja) {
          avisouLimite = true;
          // Vindo da tela do recibo, "Agora não" volta para ela: e la que esta o
          // aviso de que este recibo ficou sem QR.
          // A vitrine em tela cheia por cima do recibo recem-gerado conta como
          // o recibo: e para ele que o "Agora não" tem de voltar.
          const motivo = `Você usou os ${limite} recibos deste mês do plano Grátis: o recibo novo `
            + 'ficou sem link e sem QR para o passageiro. O Pro libera recibos ilimitados.';
          // Ja na assinatura (talvez com a compra andando): so o motivo. Reabrir
          // zerava a escolha e remarcava o anual por cima do plano que ele tocou.
          if (!$('tela-assinatura').hidden) {
            $('motivo-pro').textContent = motivo;
          } else {
            if (!$('tela-recibo').hidden || (!$('tela-vitrine').hidden && vitrineCheiaOrigem === 'recibo')) {
              voltarDaAssinaturaParaRecibo = true;
            }
            abrirAssinatura(motivo);
          }
        }
      } else if (resp.status === 400 || resp.status === 409) {
        await salvarRecibo({ ...recibo, pendente: false, recusado: (await resp.json()).erro });
      } else if (resp.status === 401) {
        // O api() ja tentou renovar. Chegar aqui e sessao morta de verdade —
        // seguir em silencio deixaria a fila crescendo para sempre.
        encerrarSessao();
        break;
      } else if (resp.status === 429 || resp.status >= 500) {
        // Servidor fora do ar ou pedindo calma: os outros da fila levariam a
        // mesma resposta. Ficam pendentes para a proxima passada.
        adiada = true;
        break;
      }
    } catch {
      adiada = true;
      break; // sem rede de verdade: tenta na próxima
    }
  }
  const restantes = (await pendentes()).length;
  if (adiada && restantes && geracao === geracaoDaSessao) reagendarSincronizacao();
  else if (!adiada) tentativasAdiadas = 0;   // o caixa tem a espera dele (reagendarCaixa)
  // O caixa sobe depois dos recibos, e o sincronizar nao espera por ele: quem
  // espera esta passada (o botao do WhatsApp, que fica travado ate ela acabar,
  // e o Salvar de Meus dados) espera o recibo, nao a copia do caixa. A passada
  // do caixa reagenda sozinha se o servidor nao respondeu.
  if (geracao === geracaoDaSessao) enviarCaixa();
  return { enviados, restantes, semCota };
}

// ── Envio do caixa ─────────────────────────────────────────────────────────
// Os lancamentos pendentes DESTE motorista, do mais antigo para o mais novo,
// em lotes de 100 (o teto do servidor por pedido). Entra no fim de cada
// sincronizar, e cada lancamento guardado agenda uma passada ~2 s depois.
// Nada sai antes da data da copia (CAIXA_A_PARTIR, no config.js).
// Cada lote leva a marca de em voo antes de sair, e cada resposta diz se o
// servidor pode ter a copia (Caixa.marcadoEmVoo e Caixa.depoisDoEnvio): e isso
// que decide se o tumulo de quem for apagado depois sobe.
const LANCAMENTOS_POR_LOTE = 100;
let passadaDoCaixa = null;       // uma passada por vez; quem chama no meio recebe a mesma
let envioDoCaixaAgendado = null;

// O caixa que parou (servidor fora, 429, sem a rota ou rede caida) tenta de
// novo sozinho, na mesma curva dos recibos (30 s, 1 min, 2, ate 5 min), mas
// com temporizador e contador so dele. Quando usava os dos recibos, o caixa
// recusado por muito tempo (servidor sem o caixa, a 0022 nao aplicada, o teto
// do dia) deixava o temporizador comum em 5 min: o recibo que caia esperava
// por ele, e nao 30 s, e o passageiro abria o QR num 404 por mais tempo.
let tentativasDoCaixa = 0;
let caixaReagendado = null;

// `tetoDoDia`: o 429 do teto diario (muitos_lancamentos). O servidor recusa
// ate a virada do dia em Brasilia, e cada lote recusado ainda soma no
// contador: insistir de 5 em 5 min so gastava pedido. Espera uma hora, e nao
// ate a meia-noite exata: com o relogio do aparelho adiantado, a tentativa
// cairia antes da virada, e a seguinte so no outro dia.
function reagendarCaixa({ tetoDoDia = false } = {}) {
  if (caixaReagendado) return;
  const atraso = tetoDoDia ? 60 * 60e3 : Math.min(30e3 * 2 ** tentativasDoCaixa, 5 * 60e3);
  tentativasDoCaixa++;
  caixaReagendado = setTimeout(() => { caixaReagendado = null; enviarCaixa(); }, atraso);
}

// Devolve { enviados, recusados, restantes, adiada } e nunca falha: chamada
// sem esperar (no fim do sincronizar), um erro viraria rejeicao solta.
function enviarCaixa() {
  if (!passadaDoCaixa) passadaDoCaixa = passarCaixa().finally(() => { passadaDoCaixa = null; });
  return passadaDoCaixa;
}

async function passarCaixa() {
  const resultado = { enviados: 0, recusados: 0, restantes: 0, adiada: false };
  // Antes da data da copia (15/12/2026, 0h de Brasilia: window.CAIXA_A_PARTIR,
  // no config.js), nada sai. O servidor recusa tudo ate la com o 503
  // "indisponivel", sem gravar, mas bastava uma tentativa sem resposta certa
  // (o sinal que cai no carro, o app que vai para o fundo com o POST no ar, o
  // 504 da borda) para o lote inteiro virar "pode estar no servidor", e o que
  // fosse apagado ainda antes da data subia depois como tumulo, com o valor, a
  // data e os litros que o servidor nunca teve. Sem POST, tudo continua "nao",
  // e o apagado antes da data fica so no aparelho. Sem marcar nada e sem
  // reagendar: a primeira passada depois da data (o lancamento novo, o recibo,
  // a volta do sinal, a abertura do app) manda o que estiver no Caixa. Com o
  // relogio do aparelho adiantado, ele tenta antes, e o portao do servidor
  // continua valendo; atrasado, a copia so comeca mais tarde.
  if (!Caixa.copiaComecou(window.CAIXA_A_PARTIR)) {
    try { resultado.restantes = (await listarLancamentos()).filter((l) => l.pendente).length; } catch { /* banco local com defeito */ }
    return resultado;
  }
  if (!token() || !(await temRede())) return resultado;
  const geracao = geracaoDaSessao;   // a passada e desta sessao, como a da fila dos recibos
  let tetoDoDia = false;             // 429 do teto diario: espera mais (ver reagendarCaixa)
  try {
    const fila = (await listarLancamentos()).filter((l) => l.pendente).sort((a, b) =>
      String(a.criado_em).localeCompare(String(b.criado_em)) || String(a.id).localeCompare(String(b.id)));
    for (let i = 0; i < fila.length && geracao === geracaoDaSessao; i += LANCAMENTOS_POR_LOTE) {
      // O lote sai do que o aparelho tem agora, e nao da fila lida no comeco:
      // o que foi apagado so aqui desde entao nao vai. E cada um fica marcado
      // em voo, gravado no disco, ANTES do POST: apagado a partir dai, ou com o
      // app morto no meio do envio, conta como "pode estar no servidor" e
      // manda o tumulo.
      const lote = (await mudarLancamentos(fila.slice(i, i + LANCAMENTOS_POR_LOTE).map((l) => l.id),
        (atual) => (atual && atual.pendente ? Caixa.marcadoEmVoo(atual) : null), { duravel: true }))
        .filter((l) => l.pendente);
      const versoes = new Map(lote.map((l) => [l.id, l.versao]));
      // O que a resposta diz de cada um do lote: [desfecho, erro] (ver
      // Caixa.depoisDoEnvio). Sai da fila so a versao que subiu: se ele editou
      // enquanto o lote viajava, o lancamento continua pendente, com a versao nova.
      const resolver = (desfechoDe) => mudarLancamentos([...versoes.keys()], (atual, id) => {
        const [desfecho, erro] = desfechoDe(id);
        const novo = Caixa.depoisDoEnvio(atual, { versao: versoes.get(id), desfecho, erro });
        if (novo && atual.pendente && !novo.pendente && atual.versao === versoes.get(id)) {
          if (desfecho === 'aceito') resultado.enviados++;
          else if (desfecho === 'recusado') resultado.recusados++;
        }
        return novo;
      });
      // "Sair" enquanto a marca era gravada: o lote nem saiu.
      if (geracao !== geracaoDaSessao) { await resolver(() => ['nada']); break; }
      if (!lote.length) continue;
      let resp, corpo = {};
      try {
        resp = await api('/api/lancamentos', {
          method: 'POST',
          body: JSON.stringify({ lancamentos: lote.map(Caixa.paraEnvio) }),
        });
        // Um 200 que nao e do servidor (o portal do wi-fi do hotel devolve a
        // pagina dele) nao e JSON: vale como rede caida.
        if (geracao === geracaoDaSessao && resp.status === 200) corpo = (await resp.json()) || {};
      } catch {
        resultado.adiada = true;   // sem rede de verdade: tenta na proxima
        // Sem resposta (rede, tempo esgotado, o portal do wi-fi): o lote pode
        // ter chegado e gravado.
        await resolver(() => ['talvez']);
        break;
      }
      // A resposta e de uma sessao que ja acabou, mas o pedido saiu.
      if (geracao !== geracaoDaSessao) { await resolver(() => ['talvez']); break; }
      if (resp.status === 200) {
        const aceitos = new Set(Array.isArray(corpo.aceitos) ? corpo.aceitos : []);
        const erros = new Map((Array.isArray(corpo.recusados) ? corpo.recusados : [])
          .filter((x) => x && x.id).map((x) => [x.id, String(x.erro || 'recusado')]));
        // O servidor cita todos os ids do lote; o que nao vier citado fica em duvida.
        await resolver((id) => (aceitos.has(id) ? ['aceito'] : erros.has(id) ? ['recusado', erros.get(id)] : ['talvez']));
      } else if (resp.status === 401) {
        // O api() ja tentou renovar: sessao morta de verdade, como na fila dos
        // recibos. O 401 nao gravou nada; a sessao acaba mesmo se o banco falhar.
        try { await resolver(() => ['nada']); } finally { encerrarSessao(); }
        break;
      } else if (resp.status === 429 || resp.status === 404 || resp.status === 405 || resp.status >= 500) {
        // Fora do ar, pedindo calma, ou sem a rota: o servidor anterior ao caixa
        // responde 405 (e nao 404) ao POST, por causa da rota de OPTIONS. Os
        // outros lotes levariam a mesma resposta; fica tudo para a proxima.
        resultado.adiada = true;
        const erro = ((await resp.json().catch(() => null)) || {}).erro;
        if (resp.status === 429) tetoDoDia = erro === 'muitos_lancamentos';
        // Nada foi gravado no 429 (o teto e contado antes), no 404 e no 405.
        // Do 5xx, so o 503 "indisponivel" garante isso: o do servidor (o
        // portao da data, o login, o contador, o banco que desfez o lote) e o
        // do api() depois de um 401 sem renovacao. Outro 5xx pode ter vindo
        // depois de gravar: o da borda ou do tempo esgotado, e o 503
        // "gravacao_incerta" do servidor (a conexao caiu no COMMIT).
        await resolver(() => [resp.status < 500 || (resp.status === 503 && erro === 'indisponivel') ? 'nada' : 'talvez']);
        break;
      } else {
        // Inesperado: fica pendente, sem marcar recusado nem insistir agora.
        // Um 4xx (400 lote_invalido, 413, o 403 da borda) nao gravou nada.
        await resolver(() => [resp.status >= 400 && resp.status < 500 ? 'nada' : 'talvez']);
        break;
      }
    }
    if (geracao !== geracaoDaSessao) return resultado;
    resultado.restantes = (await listarLancamentos()).filter((l) => l.pendente).length;
    if (resultado.adiada && resultado.restantes) reagendarCaixa({ tetoDoDia });
    else if (!resultado.adiada) tentativasDoCaixa = 0;
  } catch { /* banco local com defeito: o caixa fica para a proxima passada */ }
  return resultado;
}

// Varios lancamentos seguidos (a carga dos recibos antigos, uma despesa atras
// da outra) sobem juntos, numa passada ~2 s depois do ultimo.
function agendarEnvioDoCaixa() {
  clearTimeout(envioDoCaixaAgendado);
  envioDoCaixaAgendado = setTimeout(async () => {
    envioDoCaixaAgendado = null;
    // A passada em curso pode ter lido a fila antes deste lancamento: espera
    // ela acabar e faz outra.
    if (passadaDoCaixa) await passadaDoCaixa;
    enviarCaixa();
  }, 2000);
}

// ── Telas ──────────────────────────────────────────────────────────────────
const $ = (id) => document.getElementById(id);
const telas = ['tela-login', 'tela-cadastro', 'tela-recuperar', 'tela-inicio',
               'tela-corrida', 'tela-tarifa', 'tela-emitir', 'tela-recibo',
               'tela-assinatura', 'tela-indicar', 'tela-historico', 'tela-excluir',
               'tela-perfil', 'tela-vitrine', 'tela-caixa', 'tela-caixa-mes', 'tela-lancamento'];

// Telas de onde o motorista sai para o menu. Fechar o historico, a assinatura,
// a exclusao ou a tarifa volta para a ultima delas, e nao sempre para o
// formulario: o formulario deixou de ser a unica tela de trabalho. O Caixa
// tambem e uma: quem abre os planos pelo bloqueio do mes volta para ele.
const TELAS_BASE = ['tela-inicio', 'tela-corrida', 'tela-emitir', 'tela-caixa'];
let telaBase = 'tela-inicio';

// Quantas vezes a assinatura saiu da tela. Uma compra que espera a sessao ou a
// loja so segue se ele nao saiu no meio: sair e voltar em seguida nao pode
// fazer a loja abrir sozinha com o plano do toque antigo.
let saidasDaAssinatura = 0;

function mostrar(qual) {
  if (qual !== 'tela-assinatura' && !$('tela-assinatura').hidden) saidasDaAssinatura++;
  telas.forEach((t) => { $(t).hidden = t !== qual; });
  if (TELAS_BASE.includes(qual)) telaBase = qual;
  // A volta ao recibo vale so enquanto a assinatura esta na tela. Saindo dela
  // por outro caminho (marca, menu), um 402 depois devolvia o motorista a um
  // recibo antigo em vez de onde ele estava.
  if (qual !== 'tela-assinatura') voltarDaAssinaturaParaRecibo = false;
  window.scrollTo(0, 0);
}

// Sem refazer nada: o formulario e a corrida voltam como estavam, com o que
// o motorista ja tinha digitado. So o inicio se redesenha, porque o aviso da
// corrida aberta pode ter mudado.
function voltarParaBase() {
  if (telaBase === 'tela-inicio') { irParaInicio(); return; }
  // O Caixa tambem se redesenha: o lancamento que ele acabou de fazer, ou o
  // Pro que acabou de assinar pelo bloqueio, tem de aparecer na volta.
  if (telaBase === 'tela-caixa') { abrirCaixa(diaDoCaixa); return; }
  if (telaBase === 'tela-corrida') desenharCorrida();
  mostrar(telaBase);
}

// O wa.me exige o numero com codigo do pais. Sem isso o WhatsApp abre sem
// destinatario e o motorista so consegue enviar se ja tiver o passageiro
// salvo na agenda — o problema que este botao existe para resolver.
//
// A classificacao e por tamanho, nao por prefixo: o DDD 55 existe (Santa
// Maria/RS), entao "5598765432", de 10 digitos, e DDD + fixo e vira
// "555598765432", nao um numero ja internacional.
//
// Fora do Brasil vale o codigo do pais do motorista (vem com a sessao): o
// passageiro de uma corrida na Costa Rica dita um numero de la. Com + na
// frente, o numero ja e internacional em qualquer pais. Mesma regra do servidor.
function foneE164(valor, pais = paisAtual(), ddi = ddiAtual()) {
  const bruto = String(valor || '').trim();
  let d = bruto.replace(/\D/g, '');
  if (bruto.startsWith('+')) return d.length >= 8 && d.length <= 15 ? d : '';
  if (pais !== 'BR') {
    if (d.startsWith('00')) d = d.slice(2);
    else if (!ddi) return '';
    else if (!(d.startsWith(ddi) && d.length >= ddi.length + 7)) d = ddi + d.replace(/^0+/, '');
    return d.length >= 8 && d.length <= 15 ? d : '';
  }
  if (d.startsWith('00')) d = d.slice(2);
  d = d.replace(/^0+/, '');
  if (d.length === 10 || d.length === 11) return '55' + d;
  if (d.length === 12 || d.length === 13) return d;
  return '';
}

// Por que o numero digitado nao serve para o wa.me. Devolve '' quando serve.
//
// Existe porque o botao sumia calado: um numero sem DDD, ou com um digito a
// menos, e indistinguivel de campo vazio para o foneE164, e o motorista ficava
// sem entender por que nao dava para enviar. Aconteceu na rua com "499459913".
function motivoFoneInvalido(valor) {
  const d = String(valor || '').replace(/\D/g, '');
  if (!d) return '';                       // vazio e escolha, nao erro
  if (foneE164(valor)) return '';
  if (paisAtual() !== 'BR') return 'Número incompleto. Digite com o código da cidade, ou com + e o código do país.';
  if (d.length < 10) return 'Faltam dígitos. Use DDD + número: 45 99999-9999.';
  return 'Número muito longo. Use DDD + número: 45 99999-9999.';
}

function emailInvalido(valor) {
  const e = emailLimpo(valor);
  if (!e) return '';
  const [usuario, dominio, ...sobra] = e.split('@');
  const bom = usuario && dominio && !sobra.length && /\.[^.]+$/.test(dominio)
    && !/\s/.test(e) && e.length <= 254;
  return bom ? '' : 'E-mail incompleto. Exemplo: nome@empresa.com.br';
}

function mostrarDica(idCampo, idDica, motivo) {
  const dica = $(idDica);
  dica.textContent = motivo(($(idCampo).value));
  dica.hidden = !dica.textContent;
}

const revisarWhats = () => mostrarDica('whats', 'dica-whats', motivoFoneInvalido);
const revisarEmail = () => mostrarDica('email-passageiro', 'dica-email', emailInvalido);
$('whats').addEventListener('input', revisarWhats);
$('email-passageiro').addEventListener('input', revisarEmail);

// Pontua CPF e CNPJ. Nao valida digito verificador de proposito: o campo e
// opcional, e recusar um documento ditado errado trocaria um recibo util por
// um erro na tela, com o passageiro esperando dentro do carro.
// Fora do Brasil, 11 digitos nao sao CPF: o documento fica como veio.
function documentoBR(valor) {
  if (paisAtual() !== 'BR') return String(valor || '').trim();
  const d = String(valor || '').replace(/\D/g, '');
  if (d.length === 11) return `${d.slice(0,3)}.${d.slice(3,6)}.${d.slice(6,9)}-${d.slice(9)}`;
  if (d.length === 14) return `${d.slice(0,2)}.${d.slice(2,5)}.${d.slice(5,8)}/${d.slice(8,12)}-${d.slice(12)}`;
  return String(valor || '').trim();
}

// CNPJ tem 14 digitos, CPF tem 11. O campo da razao social so existe para o
// primeiro: sem o nome da empresa, o recibo nao serve para lancar a despesa.
// Some junto quando o motorista troca para CPF, e o valor vai junto — senao um
// nome de empresa ficaria pendurado num recibo de pessoa fisica.
function ehCNPJ(documento) {
  return paisAtual() === 'BR' && String(documento || '').replace(/\D/g, '').length === 14;
}

function atualizarCampoRazaoSocial() {
  const mostrar = ehCNPJ($('documento').value);
  $('campo-razao-social').hidden = !mostrar;
  if (!mostrar) $('razao-social').value = '';
}

$('documento').addEventListener('input', atualizarCampoRazaoSocial);

// ── Pais e moeda ───────────────────────────────────────────────────────────
//
// O app esta a venda em 175 paises e ja tem motorista fora do Brasil. Pais,
// moeda, simbolo, casas decimais e codigo de discagem vem com a sessao e ficam
// guardados: o recibo sai certo sem sinal. Cada recibo leva a moeda de quando
// foi emitido, como no servidor — trocar de moeda depois nao muda recibo feito.
const moedaAtual = () => ({
  codigo: Guardado.get('moeda') || 'BRL',
  simbolo: Guardado.get('moeda_simbolo') || 'R$',
  casas: Number.isInteger(Guardado.get('moeda_casas')) ? Guardado.get('moeda_casas') : 2,
});
const paisAtual = () => Guardado.get('pais') || 'BR';
const ddiAtual = () => Guardado.get('ddi') || '55';
const simboloDe = (d) => (d && d.moeda_simbolo) || 'R$';
const rotuloDocumentoDe = (d) => (d && d.pais && d.pais !== 'BR' ? 'Documento' : 'CPF/CNPJ');

// Mesma regra do servidor (_separadores_do_valor): com ponto e virgula, o
// ultimo separa os centavos; um separador repetido e de milhar; um separador
// so, seguido de exatamente 3 digitos ("1.500", "15,000"), e de milhar.
function separadoresDoValor(bruto) {
  if (bruto.includes(',') && bruto.includes('.')) {
    const dec = bruto.lastIndexOf(',') > bruto.lastIndexOf('.') ? ',' : '.';
    const mil = dec === ',' ? '.' : ',';
    return bruto.split(mil).join('').replace(dec, '.');
  }
  for (const sep of [',', '.']) {
    if (!bruto.includes(sep)) continue;
    const partes = bruto.split(sep);
    const inteiro = partes[0].replace(/^-/, '');
    const deMilhar = partes.slice(1).every((p) => /^\d{3}$/.test(p))
      && /^\d{1,3}$/.test(inteiro) && inteiro !== '0';
    if (partes.length > 2 || deMilhar) return deMilhar ? bruto.split(sep).join('') : bruto;
    return bruto.replace(sep, '.');
  }
  return bruto;
}

// O valor digitado sem o que nao e numero: espaco de qualquer tipo ("1 500,00",
// "15 000", que o teclado poe sozinho) e o simbolo nas pontas ("R$ 45"). Uma
// limpeza so para validar, mostrar e converter: o recibo aceitava "R$ 45", e
// converter sem ela (separadoresDoValor no texto cru) dava NaN no mesmo valor.
function valorLimpo(texto) {
  return String(texto || '').replace(/\s/g, '').replace(/^[^\d,.-]+/, '').replace(/[^\d,.-]+$/, '');
}

// Texto digitado -> decimal com ponto ("R$ 1.500,50" -> "1500.50"), pela regra
// que aceitou o recibo (motivoValorInvalido). E o que vai para o Caixa.centavosDe.
function decimalDoValor(texto) {
  return separadoresDoValor(valorLimpo(texto));
}

// "1500" ou "1.500" → "1.500,00"; "15000" em guarani (0 casas) → "15.000".
function valorExibido(texto, casas = moedaAtual().casas) {
  const bruto = valorLimpo(texto);
  const n = Number(separadoresDoValor(bruto));
  if (!Number.isFinite(n)) return String(texto || '').replace('.', ',');
  return n.toLocaleString('pt-BR', { minimumFractionDigits: casas, maximumFractionDigits: casas });
}

function aplicarMoedaNaTela() {
  const m = moedaAtual();
  document.querySelectorAll('.simbolo-moeda').forEach((el) => { el.textContent = m.simbolo; });
  mostrarMoedaDoLancamento();   // o do lancamento e o da moeda dele, nao o da sessao
  $('valor').placeholder = (45).toLocaleString('pt-BR', { minimumFractionDigits: m.casas, maximumFractionDigits: m.casas });
  $('rotulo-documento').textContent = paisAtual() === 'BR'
    ? 'CPF ou CNPJ do passageiro (opcional)' : 'Documento do passageiro (opcional)';
}

// Lista de paises e moedas para o cadastro: do servidor, com a ultima copia
// guardada para quando a rede falhar; sem nenhuma das duas fica so o Brasil.
async function carregarPaises() {
  let lista = null;
  try {
    const r = await api('/api/paises');
    if (r.ok) { lista = await r.json(); Guardado.set('paises', lista); }
  } catch { /* sem rede: usa a copia */ }
  lista = lista || Guardado.get('paises');
  if (!lista) return;
  $('c-pais').innerHTML = lista.paises
    .map((p) => `<option value="${p.codigo}" data-moeda="${p.moeda}">${p.nome}</option>`).join('');
  $('c-moeda').innerHTML = lista.moedas
    .map((m) => `<option value="${m.codigo}">${m.nome} (${m.simbolo})</option>`).join('');
  $('c-pais').value = 'BR';
  $('c-moeda').value = 'BRL';
}

$('c-pais').addEventListener('change', () => {
  const opcao = $('c-pais').selectedOptions[0];
  if (opcao && opcao.dataset.moeda) $('c-moeda').value = opcao.dataset.moeda;
  $('rotulo-c-cpf').textContent = $('c-pais').value === 'BR' ? 'CPF *' : 'Documento de identidade *';
});

// O servidor confere de novo; aqui e so tirar o obvio: espaco que o teclado
// do celular acrescenta sozinho e maiuscula do corretor.
function emailLimpo(valor) {
  return String(valor || '').trim().toLowerCase();
}

// Vira anuncio do motorista no recibo: quem recebeu tem como chamar de novo
// sem procurar o contato.
function chamadaDoMotorista(m) {
  const fone = (m && m.whatsapp) || '';
  return fone ? `Precisou de corrida? Me chame no WhatsApp: ${fone}` : '';
}

function formatarBR(iso) {
  if (!iso) return '-';
  const [a, m, d] = iso.split('-');
  return d && m && a ? `${d}/${m}/${a}` : iso;
}

// Por que o servidor recusou, em palavras. O codigo cru ('limite_mensal')
// aparecia no historico como se fosse defeito do app.
function motivoRecusa(codigo) {
  return {
    limite_mensal: 'limite de recibos do mês',
    rid_de_outro_motorista: 'código já usado',
    // Servidor anterior ao nome opcional recusando recibo sem nome.
    campos_obrigatorios: 'faltou um campo obrigatório',
    // Os demais 400 de /api/recibos. Aparecem no aviso de recibo sem QR.
    valor_invalido: 'valor inválido',
    km_invalido: 'km inválido',
    campo_longo: 'um campo passou do tamanho',
    rid_invalido: 'código inválido',
  }[codigo] || codigo;
}

// Mostra o endereco digitado, para o motorista conferir antes de mandar, e
// depois vira confirmacao. O e-mail so sai quando ele toca no botao.
// O recibo ja foi emitido: aqui nao da para corrigir, so explicar por que o
// botao nao esta ali. Emitir de novo com o numero certo e o caminho.
function estadoDoWhats(recibo) {
  const motivo = motivoFoneInvalido(recibo.dados.whatsapp_passageiro);
  return motivo ? `⚠ WhatsApp ${recibo.dados.whatsapp_passageiro}: ${motivo}` : '';
}

function estadoDoEmail(recibo) {
  const para = recibo.dados.email_passageiro;
  if (!para) return '';
  return recibo.email_enviado ? `✉ Enviado para ${para}` : `✉ E-mail: ${para}`;
}

function estadoDoRecibo(recibo) {
  if (recibo.pendente) return '⏳ Aguardando sinal para sincronizar';
  if (recibo.recusado) return `⚠ Não enviado: ${motivoRecusa(recibo.recusado)}`;
  return '✓ Sincronizado';
}

// Saida e chegada em linha do tempo, cada uma com a sua hora: o mesmo desenho
// da pagina do recibo e do PDF.
function paradaDoRecibo(classe, rotulo, hora, onde) {
  return `
      <li class="recibo-parada ${classe}">
        <span class="recibo-parada-marca" aria-hidden="true"></span>
        <div class="recibo-parada-texto">
          <div>${hora ? `<span class="recibo-parada-hora">${hora}</span>` : ''}<span class="recibo-parada-rotulo">${rotulo}</span></div>
          <div class="recibo-parada-onde">${onde || '-'}</div>
        </div>
      </li>`;
}

// O trajeto que o recibo levou: o caminho que o GPS gravou na corrida, sem as
// pontas. So numeros entram no desenho (o Trajeto.doRecibo recusa o resto).
// '' sem trajeto.
function mapaDoRecibo(recibo) {
  const d = recibo && recibo.dados;
  const T = window.Trajeto;
  const legenda = 'Trajeto pelo GPS do motorista (aproximado). O começo e o fim do caminho não aparecem.';
  // O mapa de ruas, se ja esta no aparelho (so de recibo que tem trajeto).
  const ruas = d && d.trajeto && T && T.doRecibo(d.trajeto).length >= 2 ? mapasNaMemoria.get(recibo.rid) : null;
  if (ruas) {
    return `
    <figure class="recibo-mapa recibo-mapa-ruas">
      <img src="data:image/jpeg;base64,${ruas.base64}" width="${Number(ruas.largura) || 1280}" height="${Number(ruas.altura) || 720}" alt="Mapa de ruas com o trajeto da corrida">
      <figcaption>${legenda}<span class="recibo-mapa-creditos">${MAPA_CREDITOS}</span></figcaption>
    </figure>`;
  }
  // Os 18 de baixo sao da barra de escala: o traco e as marcas nao descem ate la.
  const forma = T && d ? T.paraSvg(T.doRecibo(d.trajeto), { largura: 320, altura: 152, margem: 18 }) : null;
  if (!forma) return '';
  const escala = T.escalaDoDesenho(forma.metrosPorPixel);
  const [x0, y0] = forma.inicio, [x1, y1] = forma.fim;
  return `
    <figure class="recibo-mapa">
      <svg viewBox="0 0 320 170" role="img" aria-label="Desenho do trajeto da corrida, gravado pelo GPS">
        <path class="recibo-mapa-linha" d="${forma.d}"/>
        <circle class="recibo-mapa-saida" cx="${x0}" cy="${y0}" r="5"/>
        <rect class="recibo-mapa-chegada" x="${x1 - 5}" y="${y1 - 5}" width="10" height="10"/>
        ${escala ? `<path class="recibo-mapa-escala" d="M10 161v-5M10 161h${escala.pixels}M${10 + escala.pixels} 161v-5"/>
        <text class="recibo-mapa-escala-texto" x="${15 + escala.pixels}" y="164">${escala.texto}</text>` : ''}
      </svg>
      <figcaption>${legenda}</figcaption>
    </figure>`;
}

function montarRecibo(recibo) {
  const d = recibo.dados, m = recibo.motorista || {};
  // Com o logo do motorista (o que o recibo levou na emissao), ele ocupa o
  // lugar da nossa marca, como na pagina online e no PDF.
  const logo = logoDoRecibo(recibo);
  const duracao = duracaoDaCorrida(d);
  return `
    <div class="recibo-topo">
      ${logo
        ? `<img class="recibo-logo" src="data:image/jpeg;base64,${logo.base64}" alt="Logotipo do motorista">`
        : '<img class="recibo-marca" src="img/marca-recibo.png" alt="Recibo Táxi">'}
      <div class="recibo-topo-id">
        <span class="recibo-rotulo">Recibo de corrida</span>
        <span class="recibo-id">#${recibo.rid}</span>
      </div>
    </div>
    <div class="recibo-valor">${simboloDe(d)} ${d.valor_exibido}</div>
    ${blocoQr(recibo)}
    <ol class="recibo-trajeto">
      ${paradaDoRecibo('recibo-parada-inicio', 'Saída', d.hora, d.origem)}
      ${paradaDoRecibo('recibo-parada-fim', 'Chegada', d.hora_fim, d.destino)}
    </ol>
    ${mapaDoRecibo(recibo)}
    <dl class="recibo-dados">
      ${d.passageiro ? `<dt>Passageiro</dt><dd>${d.passageiro}</dd>` : ''}
      ${d.documento_passageiro ? `<dt>${rotuloDocumentoDe(d)}</dt><dd>${d.documento_passageiro}</dd>` : ''}
      ${d.razao_social ? `<dt>Razão social</dt><dd>${d.razao_social}</dd>` : ''}
      <dt>Data</dt><dd>${formatarBR(d.data)}</dd>
      ${d.km ? `<dt>Distância</dt><dd>${kmTexto(d.km)}</dd>` : ''}
      ${duracao ? `<dt>Duração</dt><dd>${duracao}</dd>` : ''}
      <dt>Pagamento</dt><dd>${d.forma_pagamento}</dd>
      <dt>Motorista</dt><dd>${m.full_name || ''}</dd>
      <dt>Placa</dt><dd>${m.plate || ''}</dd>
      ${cooperativaDe(m) ? `<dt>Cooperativa</dt><dd>${cooperativaDe(m)}</dd>` : ''}
      ${m.whatsapp ? `<dt>WhatsApp</dt><dd>${m.whatsapp}</dd>` : ''}
    </dl>
    ${chamadaDoMotorista(m) ? `<p class="recibo-chamada">${chamadaDoMotorista(m)}</p>` : ''}
    <p class="recibo-estado">${estadoDoRecibo(recibo)}</p>
    ${estadoDoEmail(recibo) ? `<p class="recibo-estado">${estadoDoEmail(recibo)}</p>` : ''}
    ${estadoDoWhats(recibo) ? `<p class="recibo-estado">${estadoDoWhats(recibo)}</p>` : ''}`;
}

// Desenha o recibo e prepara o link do WhatsApp a partir do MESMO objeto.
// Eram duas coisas separadas e elas saiam de sincronia: o corpo era redesenhado
// depois do envio, o link nao, e o passageiro recebia mensagem sem o endereco.
function mostrarRecibo(recibo) {
  const caixa = $('recibo');
  // Redesenhar o MESMO recibo (o sinal voltou) nao fecha o QR que o
  // motorista abriu para mostrar ao passageiro.
  const qrAberto = caixa.dataset.rid === recibo.rid && !!caixa.querySelector('details.recibo-qr[open]');
  caixa.innerHTML = montarRecibo(recibo);
  reciboMostrado = recibo;
  caixa.dataset.rid = recibo.rid;
  caixa.dataset.estado = estadoDoRecibo(recibo);
  if (qrAberto) caixa.querySelector('details.recibo-qr')?.setAttribute('open', '');
  const fone = foneE164(recibo.dados.whatsapp_passageiro);
  $('btn-whats').hidden = !fone;
  $('btn-compartilhar').className = fone ? 'secundario' : 'primario';

  const para = recibo.dados.email_passageiro;
  $('btn-email').hidden = !para;
  $('btn-email').textContent = recibo.email_enviado
    ? 'Enviar por e-mail de novo' : 'Enviar por e-mail';
  $('aviso-email').hidden = true;
  $('aviso-email').classList.remove('erro');
  if (fone) {
    const msg = encodeURIComponent(textoParaCompartilhar(recibo));
    $('btn-whats').href = `https://wa.me/${fone}?text=${msg}`;
  } else {
    // Sem isto o href do recibo ANTERIOR continuava no botao.
    $('btn-whats').removeAttribute('href');
  }
  // O recibo tem logo e a imagem ainda nao foi lida do banco do aparelho (o
  // app acabou de abrir): le e redesenha, se a tela ainda mostra este recibo.
  const logoId = String((recibo.dados || {}).logo_id || '');
  if (logoId && !logosNaMemoria.has(logoId)) {
    lerLogo(logoId).then((logo) => {
      if (logo && caixa.dataset.rid === recibo.rid && !$('tela-recibo').hidden) mostrarRecibo(recibo);
    }).catch(() => {});
  }
  // O mapa de ruas do trajeto: do banco do aparelho ou, se o recibo ja subiu,
  // do servidor. Enquanto nao chega, a tela fica com o traco em vetor e
  // pede de novo sozinha (ver acompanharMapa).
  if ((recibo.dados || {}).trajeto && !mapasNaMemoria.has(recibo.rid)) acompanharMapa(recibo.rid);
}

// Leva para a tela do recibo, venha ele de ser emitido, do historico ou do
// lancamento do caixa (`doCaixa`: a volta e para o caixa).
function abrirRecibo(recibo, { doHistorico = false, recemGerado = false, doCaixa = false } = {}) {
  $('btn-compartilhar').dataset.rid = recibo.rid;
  $('btn-voltar-historico').hidden = !doHistorico;
  $('btn-voltar-caixa').hidden = !doCaixa;
  // A vitrine dos planos e so do recibo que acabou de ser gerado: o mesmo
  // recibo reaberto pelo historico nao a mostra de novo.
  vitrineReciboRid = recemGerado ? recibo.rid : '';
  mostrarRecibo(recibo);
  mostrar('tela-recibo');
  mostrarVitrineDoRecibo();
}

// Enquanto o recibo nao subiu, o link existe mas a pagina do outro lado nao —
// enviar agora manda ao passageiro um endereco que da 404. Entao: tenta subir,
// segura o botao por no maximo cinco segundos e redesenha com o que voltou.
//
// Vale para o recibo recem-emitido e para o reaberto pelo historico. O
// historico e caminho novo e trazia o mesmo defeito de volta: recibo parado na
// fila, motorista reenvia, passageiro recebe link morto.
//
// Offline nao espera nada: nao ha o que esperar, e o WhatsApp tambem nao
// enviaria. O recibo sobe quando o sinal voltar e o mesmo link passa a valer.
async function esperarSubir(rid) {
  const subiu = sincronizar().then(async () => {
    const atual = (await listarRecibos()).find((r) => r.rid === rid);
    // So redesenha se a tela ainda mostra ESTE recibo. Com sinal fraco, o
    // envio lento do recibo anterior terminava depois de o motorista emitir
    // o seguinte e trocava a tela de volta: o passageiro novo lia o QR do
    // anterior e recebia o recibo de outra pessoa.
    if (atual && $('btn-compartilhar').dataset.rid === rid) mostrarRecibo(atual);
    return atual;
  });
  if (!(await temRede())) return;
  $('btn-whats').classList.add('aguardando');
  await Promise.race([subiu, new Promise((ok) => setTimeout(ok, 5000))]);
  $('btn-whats').classList.remove('aguardando');
}

// O rid nasce no aparelho e a URL publica e deterministica a partir dele.
// Esperar o servidor devolver o endereco criava uma corrida perdida: o
// motorista toca em enviar antes da sincronizacao terminar, e a mensagem sai
// sem link. Monta sempre o mesmo endereco, no dominio proprio: o QR mostrado
// antes de o recibo subir e o link de depois sao iguais, e o endereco que o
// servidor devolve (que depende de uma variavel dele) nao muda o que o
// passageiro ja recebeu.
function linkDoRecibo(recibo) {
  return `${SITE}/recibo/${recibo.rid}`;
}

// O QR leva ao recibo online. E o caminho de quem nao deu telefone nem
// e-mail: o motorista mostra a tela e o passageiro aponta a camera do
// proprio celular. O codigo e desenhado aqui, sem rede, como o resto do
// recibo. Devolve as linhas da matriz ('1' = modulo escuro), para a tela e o
// PDF desenharem o mesmo codigo; null se a biblioteca nao carregou.
function matrizQr(texto) {
  if (typeof qrcode !== 'function' || !texto) return null;
  try {
    const qr = qrcode(0, 'M');
    qr.addData(texto);
    qr.make();
    const n = qr.getModuleCount();
    return Array.from({ length: n }, (_, l) =>
      Array.from({ length: n }, (_, c) => (qr.isDark(l, c) ? '1' : '0')).join(''));
  } catch {
    return null;
  }
}

// Cada sequencia de modulos escuros de uma linha vira um retangulo so. A
// margem branca de 4 modulos faz parte do padrao: sem ela a camera nao acha
// as bordas do codigo.
function svgDoQr(linhas) {
  const n = linhas.length, borda = 4, lado = n + 2 * borda;
  let caminho = '';
  linhas.forEach((linha, l) => {
    for (let c = 0; c < n;) {
      if (linha[c] !== '1') { c++; continue; }
      let fim = c;
      while (fim < n && linha[fim] === '1') fim++;
      caminho += `M${c + borda} ${l + borda}h${fim - c}v1h-${fim - c}z`;
      c = fim;
    }
  });
  return `<svg class="qr" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${lado} ${lado}"` +
    ' role="img" aria-label="QR Code do recibo"' +
    ` shape-rendering="crispEdges"><rect width="${lado}" height="${lado}" fill="#fff"/>` +
    `<path d="${caminho}" fill="#000"/></svg>`;
}

// QR do recibo que vai para o PDF; null quando o recibo nao vai ao ar.
function qrDoRecibo(recibo) {
  return recibo.recusado ? null : matrizQr(linkDoRecibo(recibo));
}

// Fica logo abaixo do valor, para caber na tela sem rolar quando o motorista
// vira o celular para o passageiro.
function blocoQr(recibo) {
  if (recibo.recusado) {
    // Recibo recusado nao vai ao ar: o QR abriria uma pagina vazia. No lugar
    // dele, o motivo e o que fazer, para o motorista nao procurar o QR.
    const pro = recibo.recusado === 'limite_mensal'
      ? ' Assinando o Pro, ele é publicado e o QR aparece.' : '';
    return `
      <div class="recibo-qr recibo-qr-sem">
        <p class="recibo-qr-titulo">Sem QR neste recibo</p>
        <p class="recibo-qr-legenda">Ele não foi publicado (${motivoRecusa(recibo.recusado)}),
          então o link não abre. Envie o PDF ao passageiro ou deixe que ele fotografe esta tela.${pro}</p>
      </div>`;
  }
  const linhas = qrDoRecibo(recibo);
  if (!linhas) return '';
  // Na fila, o QR ja serve: a pagina do outro lado espera o recibo chegar.
  // Mas so chega com sinal e com o app aberto, e isso o motorista precisa ler.
  const legenda = recibo.pendente
    ? 'Ainda não enviado. O passageiro já pode ler o QR: o recibo aparece para ele quando este celular tiver sinal, com o app aberto.'
    : 'O recibo abre no navegador, sem instalar aplicativo.';
  const miolo = `${svgDoQr(linhas)}<p class="recibo-qr-legenda">${legenda}</p>`;
  // Sem WhatsApp nem e-mail do passageiro, o QR e o caminho do recibo: fica
  // aberto. Com contato, os botoes resolvem, e o QR recolhido nao empurra o
  // "Enviar no WhatsApp" para baixo da tela.
  const temContato = !!foneE164(recibo.dados.whatsapp_passageiro) || !!recibo.dados.email_passageiro;
  if (temContato) {
    return `
      <details class="recibo-qr">
        <summary class="recibo-qr-titulo">Mostrar QR Code ao passageiro</summary>
        ${miolo}
      </details>`;
  }
  return `
    <div class="recibo-qr">
      <p class="recibo-qr-titulo">Aponte a câmera do celular</p>
      ${miolo}
    </div>`;
}

// Cooperativa ou associacao de taxi do motorista, com o CNPJ, quando ele
// informou no perfil do site (build 24). Mesmo formato da pagina publica.
function cooperativaDe(m) {
  const nome = ((m || {}).coop_name || '').trim(), cnpj = ((m || {}).coop_cnpj || '').trim();
  return [nome, cnpj ? `CNPJ ${cnpj}` : ''].filter(Boolean).join(' · ');
}

function documentoMascarado(d) {
  const texto = String(d.documento_passageiro || '');
  if ((d.pais || paisAtual()) !== 'BR') return texto;
  const digitos = texto.replace(/\D/g, '');
  if (digitos.length === 11) return `${digitos.slice(0, 3)}.***.***-${digitos.slice(9)}`;
  return texto;
}

function textoParaCompartilhar(recibo) {
  const d = recibo.dados;
  const linhas = [
    `✅ Recibo #${recibo.rid}`,
    ...(d.passageiro ? [`👤 Passageiro: ${d.passageiro}`] : []),
    // CPF com o meio escondido: a mensagem e encaminhavel; o PDF leva o inteiro.
    ...(d.documento_passageiro ? [`🧾 ${rotuloDocumentoDe(d)}: ${documentoMascarado(d)}`] : []),
    ...(d.razao_social ? [`🏢 Razão social: ${d.razao_social}`] : []),
    `📅 Data: ${formatarBR(d.data)}`,
    ...(horarioDe(d) ? [`🕐 Horário: ${horarioDe(d)}`] : []),
    `📍 Origem: ${d.origem}`,
    `🏁 Destino: ${d.destino}`,
    ...(d.km ? [`📏 Distância: ${kmTexto(d.km)}`] : []),
    `💰 Valor: ${simboloDe(d)} ${d.valor_exibido}`,
    `💳 Pagamento: ${d.forma_pagamento}`,
    ...(cooperativaDe(recibo.motorista) ? [`🚖 Cooperativa: ${cooperativaDe(recibo.motorista)}`] : []),
  ];
  // Recibo recusado nao vai ao ar: o link levaria a uma pagina de espera sem
  // fim. Mesmo criterio do QR.
  if (!recibo.recusado) {
    linhas.push('', '🔗 Recibo completo, para ver, imprimir ou salvar em PDF:',
                linkDoRecibo(recibo));
  }
  const chamada = chamadaDoMotorista(recibo.motorista);
  if (chamada) linhas.push('', `🚕 ${chamada}`);
  return linhas.join('\n');
}

async function atualizarSugestoesDeLocal() {
  /* Monta a lista de lugares a partir do que o motorista já digitou.
     Vale mais que uma API de lugares para este uso: taxista repete os mesmos
     endereços o dia todo, e isto funciona sem sinal. Ordena por frequência e,
     no empate, pelo mais recente. */
  const contagem = new Map();
  const recencia = new Map();

  for (const r of await listarRecibos()) {
    for (const local of [r.dados.origem, r.dados.destino]) {
      const limpo = (local || '').trim();
      if (limpo.length < 3) continue;
      const chave = limpo.toLocaleUpperCase('pt-BR');
      contagem.set(chave, (contagem.get(chave) || 0) + 1);
      if (!recencia.has(chave) || r.criado_em > recencia.get(chave)) {
        recencia.set(chave, r.criado_em);
      }
      if (!rotuloOriginal.has(chave)) rotuloOriginal.set(chave, limpo);
    }
  }

  const ordenados = [...contagem.entries()]
    .sort((a, b) => b[1] - a[1] || (recencia.get(b[0]) || '').localeCompare(recencia.get(a[0]) || ''))
    .slice(0, 40)
    .map(([chave]) => rotuloOriginal.get(chave) || chave);

  $('locais').innerHTML = ordenados.map((l) => `<option value="${l.replace(/"/g, '&quot;')}">`).join('');
}

const rotuloOriginal = new Map();

async function atualizarAvisoFila() {
  const n = (await pendentes()).length;
  const aviso = $('aviso-fila');
  aviso.hidden = n === 0;
  if (n) aviso.textContent = `${n} recibo(s) aguardando sinal. Serão enviados sozinhos.`;
  const rede = $('rede');
  rede.hidden = await temRede();
  rede.textContent = 'sem sinal';
}

// ── Cabeçalho e menu do perfil ─────────────────────────────────────────────
//
// Pro, histórico e sair viviam soltos: dois no cabeçalho da tela de emitir,
// um no rodapé dela. Fora dessa tela não existiam, e dentro dela disputavam
// espaço com o título. Agora moram no mesmo lugar, alcançável de qualquer
// tela, atrás das iniciais do motorista.

function iniciais(nome) {
  const partes = String(nome || '').trim().split(/\s+/).filter(Boolean);
  if (!partes.length) return '·';
  const ultima = partes.length > 1 ? partes[partes.length - 1][0] : '';
  return (partes[0][0] + ultima).toLocaleUpperCase('pt-BR');
}

const NOME_DO_PLANO = { free: 'Grátis', pro: 'Pro', business: 'Business' };

function atualizarCabecalho() {
  const dentro = !!token();
  $('btn-perfil').hidden = !dentro;
  if (!dentro) {
    // Apagar de verdade, e nao so esconder: o texto no DOM sobrevivia ao
    // "Sair" e o motorista seguinte podia ler o nome e o e-mail do anterior.
    fecharMenu();
    ['perfil-iniciais', 'menu-nome', 'menu-email', 'menu-plano']
      .forEach((id) => { $(id).textContent = ''; });
    return;
  }

  const m = Guardado.get('motorista') || {};
  $('perfil-iniciais').textContent = iniciais(m.full_name);
  $('menu-nome').textContent = m.full_name || 'Motorista';
  $('menu-email').textContent = m.email || '';

  // Quanto ainda cabe no mês: é a resposta para "por que existe um botão Pro".
  const plano = NOME_DO_PLANO[Guardado.get('plano')] || 'Grátis';
  const limite = Guardado.get('limite');
  $('menu-plano').textContent = limite
    ? `Plano ${plano} · ${usadosDoMes()} de ${limite} recibos este mês`
    : `Plano ${plano} · recibos ilimitados`;
}

function fecharMenu() {
  $('menu-perfil').hidden = true;
  $('menu-fundo').hidden = true;
  $('btn-perfil').setAttribute('aria-expanded', 'false');
}

$('btn-perfil').addEventListener('click', () => {
  if (!token()) { fecharMenu(); return; }
  if (!$('menu-perfil').hidden) { fecharMenu(); return; }
  atualizarCabecalho();
  $('menu-perfil').hidden = false;
  $('menu-fundo').hidden = false;
  $('btn-perfil').setAttribute('aria-expanded', 'true');
  vibrar('LIGHT');
  // O contador de recibos envelhece a cada emissão. Com sinal, chega o número
  // de agora; sem sinal, fica o último conhecido em vez de nada.
  atualizarSessao().then(atualizarCabecalho);
});

$('menu-fundo').addEventListener('click', fecharMenu);

// Escolher qualquer item fecha o menu. O que o item FAZ continua com o
// próprio botão, que já tem o seu ouvinte.
$('menu-perfil').addEventListener('click', (ev) => {
  if (ev.target.closest('button')) fecharMenu();
});

// Tocar na marca volta para o início, venha de onde vier. O formulário não é
// apagado: quem tinha posto a data de ontem e foi olhar o histórico encontra o
// recibo como deixou, voltando por "Emitir recibo".
$('btn-inicio').addEventListener('click', () => {
  fecharMenu();
  if (!token() || !$('tela-inicio').hidden) return;
  irParaInicio();
});

// ── Ações ──────────────────────────────────────────────────────────────────
$('form-login').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const erro = $('erro-login');
  erro.hidden = true;
  try {
    const resp = await api('/api/login', {
      method: 'POST',
      body: JSON.stringify({ email: $('email').value, senha: $('senha').value }),
    });
    if (!resp.ok) {
      // 401 e senha errada; 429 e teto de tentativas; 503 e o login fora do ar.
      // Dizer "senha invalida" para os tres fazia o motorista trocar a senha a toa.
      erro.textContent = resp.status === 429
        ? 'Muitas tentativas de entrar hoje. Tente amanhã ou use "Esqueci minha senha".'
        : resp.status >= 500 ? 'O serviço de login está fora do ar. Tente de novo em instantes.'
        : 'E-mail ou senha inválidos.';
      erro.hidden = false; return;
    }
    const t = await resp.json();
    entrarNaSessao(t, $('email').value);
    await iniciar();
  } catch {
    erro.textContent = 'Sem conexão. Tente de novo quando tiver sinal.';
    erro.hidden = false;
  }
});

// Tokens novos e, ANTES de qualquer /api/sessao, a identidade minima: o
// e-mail digitado. Se a /api/sessao falhar logo depois (login fora do ar por
// um minuto), o motorista entra mesmo assim e o recibo que ele emitir leva o
// e-mail como dono — nunca fica sem dono, que e o que o entregaria ao proximo
// motorista deste aparelho. O id substitui o e-mail quando a sessao chega.
function entrarNaSessao(tokens, email) {
  novaGeracaoDaSessao();
  Guardado.set('access_token', tokens.access_token);
  Guardado.set('refresh_token', tokens.refresh_token);
  Guardado.del('motorista_id');
  Guardado.set('motorista', { email: emailLimpo(email) });
}

$('btn-ir-cadastro').addEventListener('click', () => { mostrar('tela-cadastro'); carregarPaises(); });
$('btn-ir-login').addEventListener('click', () => mostrar('tela-login'));

// ── Recuperar senha ────────────────────────────────────────────────────────
// O app so pede o e-mail. O link chega por e-mail e abre a pagina do site,
// porque a senha vive no Supabase Auth e a troca acontece no servidor. Sem
// esta tela o motorista que esquecia a senha nao tinha saida dentro do app.
$('btn-ir-recuperar').addEventListener('click', () => {
  // Leva o e-mail que ele ja digitou: e o caso comum de quem errou a senha.
  $('r-email').value = $('email').value.trim();
  $('erro-recuperar').hidden = true;
  $('recuperar-enviado').hidden = true;
  $('form-recuperar').hidden = false;
  mostrar('tela-recuperar');
});
$('btn-recuperar-voltar').addEventListener('click', () => mostrar('tela-login'));

$('form-recuperar').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const erro = $('erro-recuperar');
  erro.hidden = true;
  const email = $('r-email').value.trim();
  try {
    const resp = await api('/api/recuperar-senha', {
      method: 'POST',
      body: JSON.stringify({ email }),
    });
    if (resp.status === 429) {
      erro.textContent = 'Muitos pedidos para este e-mail hoje. Tente mais tarde.';
      erro.hidden = false;
      return;
    }
    if (!resp.ok) {
      erro.textContent = 'Confira o e-mail digitado.';
      erro.hidden = false;
      return;
    }
    // A resposta e a mesma exista ou nao a conta; o aviso diz isso.
    $('form-recuperar').hidden = true;
    $('recuperar-enviado').hidden = false;
    // Deixa o e-mail pronto na tela de login para quando ele voltar.
    $('email').value = email;
  } catch {
    erro.textContent = 'Sem conexão. Recuperar a senha precisa de internet.';
    erro.hidden = false;
  }
});

$('form-cadastro').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const erro = $('erro-cadastro');
  erro.hidden = true;

  const corpo = {
    nome_completo: $('c-nome').value.trim(),
    email: $('c-email').value.trim(),
    senha: $('c-senha').value,
    whatsapp: $('c-whats').value.trim(),
    cpf: $('c-cpf').value.trim(),
    cidade: $('c-cidade').value.trim(),
    placa: $('c-placa').value.trim(),
    modelo_veiculo: $('c-modelo').value.trim(),
    indicacao: $('c-indicacao').value.trim().toUpperCase(),
    pais: $('c-pais').value,
    moeda: $('c-moeda').value,
    cooperativa: $('c-cooperativa').value.trim(),
    cnpj_cooperativa: $('c-cnpj-cooperativa').value.trim(),
  };

  const mensagens = {
    email_em_uso: 'Já existe uma conta com este e-mail.',
    pais_ou_moeda_invalido: 'Escolha o país e a moeda na lista.',
    codigo_indicacao_invalido: 'Código de indicação não encontrado. Confira com quem te indicou ou deixe em branco.',
    senha_curta: 'A senha precisa ter pelo menos 8 caracteres.',
    campos_obrigatorios: 'Preencha todos os campos marcados com *.',
    campo_longo: 'Um dos campos ficou longo demais.',
    email_invalido: 'Confira o e-mail: ele não parece válido.',
    cpf_invalido: 'Confira o CPF: os dígitos não conferem.',
    cooperativa_incompleta: 'Cooperativa: preencha o nome e o CNPJ, ou deixe os dois em branco.',
    cnpj_invalido: 'Confira o CNPJ da cooperativa: os dígitos não conferem.',
    muitas_tentativas: 'Muitos cadastros a partir desta rede hoje. Tente amanhã ou fale com o suporte.',
    indisponivel: 'Serviço indisponível agora. Tente em instantes.',
  };

  try {
    const resp = await api('/api/cadastro', { method: 'POST', body: JSON.stringify(corpo) });
    if (!resp.ok) {
      const e = await resp.json().catch(() => ({}));
      erro.textContent = mensagens[e.erro] || 'Não foi possível criar a conta.';
      erro.hidden = false;
      return;
    }
    const novo = await resp.json();
    entrarNaSessao(novo, corpo.email);
    vibrar('HEAVY');
    await iniciar();
  } catch {
    // Cadastro é a única coisa que exige rede: sem conta não há o que emitir.
    erro.textContent = 'Sem conexão. O cadastro precisa de internet — depois o app funciona offline.';
    erro.hidden = false;
  }
});

// Km rodado como o motorista digita ("12,4", "12.4", "12"); vazio e permitido.
// Um km que nao e numero para aqui, nao no servidor: o recibo ja estaria
// guardado e marcado como recusado, sem o motorista entender por que.
function kmNormalizado(valor) {
  const bruto = String(valor || '').trim().toLowerCase().replace(/\s|km/g, '');
  if (!bruto) return '';
  if (!/^\d{1,4}([.,]\d{1,2})?$/.test(bruto) || Number(bruto.replace(',', '.')) <= 0) return null;
  // O que vai ao servidor e o arredondado a uma casa: "0,04" viraria "0,0" e
  // "9999,99" viraria "10000,0", os dois recusados la (km_invalido) com o
  // recibo ja emitido. Confere o arredondado, nao o digitado.
  const km = Number(Number(bruto.replace(',', '.')).toFixed(1));
  if (!(km > 0) || km > 9999.9) return null;
  return km.toFixed(1).replace('.', ',');
}
const kmTexto = (km) => (km ? `${km} km` : '');
function horarioDe(d) {
  if (d.hora && d.hora_fim) return `${d.hora} às ${d.hora_fim}`;
  if (d.hora) return `saída ${d.hora}`;
  if (d.hora_fim) return `chegada ${d.hora_fim}`;
  return '';
}

// Moedas em que uma corrida passa de cem mil (normalize_money, no servidor):
// o teto de cada uma e o mesmo de la.
const MOEDAS_GRANDES = ['ARS', 'CLP', 'COP', 'CRC', 'PYG', 'VES'];
const tetoDoValor = (moeda) => (MOEDAS_GRANDES.includes(moeda) ? 99999999.99 : 99999.99);

// Mesmas regras do servidor (normalize_money), aplicadas ANTES de guardar.
// O recibo nasce no aparelho, com QR, e ia para a fila como estava: um valor
// que o servidor recusa ficava recusado para sempre, sem como editar, com o
// passageiro ja de posse de um link que nunca abriria. Devolve o motivo em
// palavras, ou '' quando o valor serve. `doCaixa`: o lancamento do caixa pode
// ser despesa, e a frase fala de valor, nao de corrida.
function motivoValorInvalido(texto, moeda = moedaAtual().codigo, casas = moedaAtual().casas, { doCaixa = false } = {}) {
  const bruto = valorLimpo(texto);
  if (!bruto) return doCaixa ? 'Informe o valor.' : 'Informe o valor da corrida.';
  const limpo = separadoresDoValor(bruto);
  if (!/^\d+(\.\d+)?$/.test(limpo)) return 'Valor: só o número, ex.: 45,00.';
  // Mais casas do que a moeda tem: o servidor arredonda antes de conferir
  // (0,005 vira 0,00 e e recusado), e o arredondamento dele e outro. Aqui
  // nem entra: o valor tem de ser o que o passageiro pagou.
  const decimais = (limpo.split('.')[1] || '').length;
  if (decimais > casas) {
    return casas ? `Use no máximo ${casas} casas depois da vírgula, ex.: 45,00.`
      : 'Esta moeda não usa centavos: digite só o número inteiro.';
  }
  const n = Number(limpo);
  if (!(n > 0)) return 'O valor precisa ser maior que zero.';
  if (n > tetoDoValor(moeda)) return doCaixa ? 'Valor acima do limite.' : 'Valor acima do limite para um recibo de corrida.';
  return '';
}

// Dois toques seguidos em "Gerar recibo" (o aparelho engasga, o motorista
// insiste) geravam dois recibos iguais, com rids diferentes: dois na fila,
// dois na cota, dois QR. A trava solta quando a tela do recibo ja abriu.
let emitindo = false;

$('form-recibo').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  if (emitindo) return;
  const erroRecibo = $('erro-recibo');
  erroRecibo.hidden = true;
  // Os campos obrigatorios, com aviso na tela e o campo a vista. Antes, quem
  // barrava era o proprio navegador (required), e com o campo vazio fora da
  // vista (a origem de uma corrida em que o GPS nao respondeu na saida) o
  // botao simplesmente nao reagia.
  const vazio = [['data', 'a data'], ['origem', 'a origem'], ['destino', 'o destino']].find(([id]) => !$(id).value.trim());
  if (vazio) {
    erroRecibo.textContent = `Preencha ${vazio[1]} para gerar o recibo.`;
    erroRecibo.hidden = false;
    $(vazio[0]).focus();
    return;
  }
  const km = kmNormalizado($('km').value);
  if (km === null) {
    erroRecibo.textContent = 'Km rodado: só o número, ex.: 12,4. Ou deixe em branco.';
    erroRecibo.hidden = false;
    $('km').focus();
    return;
  }
  const valor = $('valor').value.trim();
  const motivoValor = motivoValorInvalido(valor);
  if (motivoValor) {
    erroRecibo.textContent = motivoValor;
    erroRecibo.hidden = false;
    $('valor').focus();
    return;
  }
  emitindo = true;
  const rid = novoRid();
  const criadoEm = new Date().toISOString();
  // O caminho da corrida, sem as pontas, quando o GPS gravou e o motorista
  // deixou marcado "Mostrar o trajeto no recibo". Lido agora: a corrida (e o
  // traco dela) some logo depois de o recibo ser guardado.
  const trajeto = reciboDaCorrida ? trajetoParaORecibo() : '';
  const recibo = {
    rid,
    criado_em: criadoEm,
    pendente: true,
    // Quem emitiu: a fila e o historico sao deste motorista, mesmo que outro
    // entre no mesmo aparelho depois (ver ehMeu).
    dono: donoAtual(),
    motorista: Guardado.get('motorista') || {},
    dados: {
      rid,
      // Hora em que o recibo nasceu, para o servidor gravar a data certa num
      // recibo emitido sem sinal e enviado dias depois. O servidor so aceita
      // dentro do mes corrente; fora disso vale a hora dele.
      created_at: criadoEm,
      passageiro: $('passageiro').value.trim(),
      data: $('data').value,
      hora: $('hora').value,
      hora_fim: $('hora-fim').value,
      km,
      origem: $('origem').value.trim(),
      destino: $('destino').value.trim(),
      valor,
      valor_exibido: valorExibido(valor),
      // Moeda e pais de quando o recibo foi emitido: o servidor grava a moeda,
      // e a tela, o PDF e o WhatsApp mostram o simbolo certo mesmo sem sinal.
      moeda: moedaAtual().codigo,
      moeda_simbolo: moedaAtual().simbolo,
      pais: paisAtual(),
      data_exibida: formatarBR($('data').value),
      observacoes: '',
      forma_pagamento: $('forma').value,
      whatsapp_passageiro: $('whats').value.trim(),
      email_passageiro: emailLimpo($('email-passageiro').value),
      documento_passageiro: documentoBR($('documento').value),
      razao_social: ehCNPJ($('documento').value)
        ? $('razao-social').value.trim().replace(/\s+/g, ' ') : '',
      // Para medir quantos recibos saem do caminho da corrida. O servidor
      // ainda ignora o campo; passa a guardar quando a coluna existir.
      ...(reciboDaCorrida ? { via_corrida: true } : {}),
      ...(trajeto ? { trajeto } : {}),
      // O logo que vale AGORA (aprovado, Pro e com a imagem no aparelho), ou
      // vazio. Vai sempre: e com a chave que o servidor sabe que este app
      // imprime o logo no PDF e usa na pagina o mesmo que saiu aqui.
      logo_id: await logoParaEmitir(),
    },
  };

  try {
    try {
      await salvarRecibo(recibo);        // primeiro guarda, depois tenta enviar
    } catch (e) {
      anotarErro('guardar-recibo', e);
      // No recibo da corrida, recarregar resolve e nao perde nada: a corrida
      // encerrada volta no inicio, com o valor e a chegada. No avulso, fica o
      // aviso, com o que ele digitou na tela.
      if (recuperarBanco()) return;
      erroRecibo.textContent = 'Não foi possível guardar o recibo no aparelho. Feche o app, abra de novo e tente outra vez.';
      erroRecibo.hidden = false;
      return;
    }
    // A receita do recibo entra no caixa, sem esperar e sem deixar uma falha
    // chegar aqui: o recibo e o que importa, com o passageiro esperando.
    lancarReciboNoCaixa(recibo).catch(() => {});
    vibrar('HEAVY');
    $('form-recibo').reset();
    atualizarCampoRazaoSocial();   // o reset limpa o valor, nao o que eu escondi
    revisarWhats(); revisarEmail();
    // A corrida acabou de virar recibo: some do início junto com a dica.
    if (reciboDaCorrida) { apagarCorrida(); limparCorridaDoFormulario(); }
    preencherDataEHora();     // o próximo recibo já nasce com a hora certa

    abrirRecibo(recibo, { recemGerado: true });
    // No Gratis, os planos cobrem a tela; "Agora não" mostra este recibo.
    mostrarVitrineCheia('recibo', rid);
  } finally {
    emitindo = false;   // aconteca o que acontecer, o botao nao fica morto
  }

  await esperarSubir(rid);
  await atualizarAvisoFila();
  atualizarVitrines();   // o recibo subiu (ou nao): a contagem do mes muda de lugar
});

// O Share.share() do iOS abre a folha do sistema, que lista contatos salvos —
// o passageiro de uma corrida avulsa nunca esta la. Por isso um link direto.
//
// E um <a href> de verdade, e nao um botao com window.open, por dois motivos:
// a WKWebView bloqueia popup aberto fora do gesto do usuario, e o nosso
// handler tinha um await antes do open — quando a promessa resolvia o gesto ja
// tinha expirado e o toque nao fazia nada. Alem disso, navegacao para fora da
// origem o Capacitor entrega ao sistema, que reconhece o wa.me como universal
// link e abre o WhatsApp. O href e montado ao exibir o recibo, nao no clique.
//
// Sem target="_blank" de proposito: com ele a navegacao vira popup e cai em
// createWebViewWith, o mesmo caminho que engolia o toque. Verificado no
// simulador — navegacao simples para fora da origem faz o Capacitor entregar
// ao sistema, e o Safari abre por cima do app.
$('btn-whats').addEventListener('click', () => vibrar());

// O unico caminho do e-mail. Emitir nao manda nada: preencher o campo e uma
// coisa, mandar e outra, e cada envio tem custo.
//
// Recibo que ainda esta na fila nao existe no servidor, e o envio responderia
// 404. Entao sobe primeiro, e so depois manda.
$('btn-email').addEventListener('click', async () => {
  const rid = $('btn-compartilhar').dataset.rid;
  const aviso = $('aviso-email');
  const botao = $('btn-email');
  vibrar();

  const dizer = (texto, ehErro = false) => {
    aviso.textContent = texto;
    aviso.classList.toggle('erro', ehErro);
    aviso.hidden = false;
  };

  botao.disabled = true;
  try {
    let recibo = (await listarRecibos()).find((r) => r.rid === rid);
    if (!recibo) return;

    if (recibo.pendente) {
      dizer('Subindo o recibo…');
      await esperarSubir(rid);
      recibo = (await listarRecibos()).find((r) => r.rid === rid);
      if (!recibo || recibo.pendente) {
        dizer('O recibo ainda não subiu. Tente de novo quando tiver sinal.', true);
        return;
      }
    }

    dizer('Enviando…');
    const resp = await api(`/api/recibos/${rid}/email`, { method: 'POST' });
    if (resp.ok) {
      const atualizado = { ...recibo, email_enviado: true };
      await salvarRecibo(atualizado);
      mostrarRecibo(atualizado);          // redesenha: some o aviso e muda o rotulo
      dizer(`Enviado para ${recibo.dados.email_passageiro}.`);
      vibrar('HEAVY');
      return;
    }
    // 401 aqui e sessao morta de verdade (o api() ja tentou renovar): o
    // caminho e o login, como nos outros chamadores, e nao um aviso que o
    // motorista nao tem como resolver nesta tela.
    if (resp.status === 401) { encerrarSessao(); return; }
    dizer({
      404: 'Este recibo ainda não chegou ao servidor.',
      400: 'Este recibo não tem e-mail do passageiro.',
      429: 'Você atingiu o limite de e-mails de hoje.',
      502: 'O provedor de e-mail recusou. Tente de novo em instantes.',
      503: 'O serviço está fora do ar agora. Tente de novo em instantes.',
    }[resp.status] || 'Não foi possível enviar agora.', true);
  } catch {
    dizer('Sem conexão. Tente quando tiver sinal.', true);
  } finally {
    botao.disabled = false;
  }
});

$('btn-compartilhar').addEventListener('click', async () => {
  const rid = $('btn-compartilhar').dataset.rid;
  const recibo = (await listarRecibos()).find((r) => r.rid === rid);
  if (!recibo) return;
  vibrar();

  const texto = textoParaCompartilhar(recibo);
  const { Share, Filesystem } = P();

  // No aparelho, manda o PDF junto: o passageiro recebe um documento, não um
  // texto solto — e funciona mesmo sem sinal, porque o PDF é gerado local.
  if (Share && Filesystem) {
    try {
      const nomeArquivo = `recibo-${rid}.pdf`;
      const escrito = await Filesystem.writeFile({
        path: nomeArquivo,
        // O logo que o recibo levou na emissao, se a imagem esta no aparelho;
        // sem ela, o PDF sai com a marca do Recibo Taxi.
        data: pdfDoRecibo(recibo, {
          link: linkDoRecibo(recibo), qr: qrDoRecibo(recibo),
          logo: await lerLogo(String(recibo.dados.logo_id || '')).catch(() => null),
          // O mapa de ruas do trajeto, se ja esta no aparelho ou chega em 4 s.
          mapa: await mapaParaOPdf(recibo),
        }),
        directory: 'CACHE',
      });
      await Share.share({
        title: `Recibo #${rid}`,
        text: texto,
        files: [escrito.uri],
        dialogTitle: 'Enviar recibo',
      });
      depoisDeEntregar(rid);
      return;
    } catch (e) {
      // PDF falhou: cai para texto puro em vez de deixar o motorista na mão.
    }
  }

  if (Share) { await Share.share({ title: `Recibo #${rid}`, text: texto }); depoisDeEntregar(rid); return; }
  if (navigator.share) { await navigator.share({ title: `Recibo #${rid}`, text: texto }); return; }

  const fone = foneE164(recibo.dados.whatsapp_passageiro);
  window.open(`https://wa.me/${fone}?text=${encodeURIComponent(texto)}`, '_blank');
});

// ── Pedido de avaliação ────────────────────────────────────────────────────
//
// Ficha sem nota perde instalação na busca das lojas. O pedido é o da própria
// loja (In-App Review do Google, StoreKit da Apple): é ela que decide se a
// janela aparece, e cada uma tem a sua cota. A Apple mostra no máximo 3 vezes
// por ano e nunca no TestFlight. O app só escolhe a hora:
//   - logo depois de o recibo ser entregue, pelo WhatsApp ou pelo PDF: o
//     trabalho acabou, e não é a tela em que o passageiro está lendo o QR;
//   - só se ESSE recibo foi aceito pelo servidor: um recibo recusado por
//     limite, ou ainda na fila, é a pior hora para pedir nota;
//   - no 3º, no 10º e no 25º recibo aceito pelo servidor, uma vez cada;
//   - nunca com corrida aberta, e no máximo uma vez a cada 30 dias.
// Nada em troca da nota: as duas lojas proíbem avaliação incentivada.
const MARCOS_DA_AVALIACAO = [3, 10, 25];
const INTERVALO_DA_AVALIACAO = 30 * 864e5;
// Voltar ao app muito depois de entregar já é outro trabalho, talvez com outro
// passageiro no carro: aí não pede.
const JANELA_DEPOIS_DE_ENTREGAR = 10 * 60e3;
let entregueEm = 0;
let entregueRid = '';
let pedindoAvaliacao = false;

async function talvezPedirAvaliacao(rid) {
  const loja = P().InAppReview;
  if (!nativo() || !loja || pedindoAvaliacao || corridaAtual()) return;
  pedindoAvaliacao = true;
  try {
    const lista = await listarRecibos();
    const entregue = lista.find((r) => r.rid === rid);
    if (!entregue || entregue.pendente || entregue.recusado) return;
    const aceitos = lista.filter((r) => !r.pendente && !r.recusado).length;
    // pop(), e nao at(-1): o app roda desde o iOS 15.0, e o at() e do 15.4.
    const marco = MARCOS_DA_AVALIACAO.filter((m) => m <= aceitos).pop() || 0;
    if (marco <= (Guardado.get('avaliacao_marco') || 0)) return;
    if (Date.now() - (Guardado.get('avaliacao_pedida_em') || 0) < INTERVALO_DA_AVALIACAO) return;
    // Um instante para a tela voltar. Se o motorista já saiu do recibo, fica
    // para a próxima entrega.
    await new Promise((ok) => setTimeout(ok, 1000));
    if ($('tela-recibo').hidden || document.visibilityState !== 'visible') return;
    Guardado.set('avaliacao_marco', marco);
    Guardado.set('avaliacao_pedida_em', Date.now());
    await loja.requestReview();
  } catch {
    // Sem a avaliação não se perde nada: o recibo já foi entregue.
  } finally {
    pedindoAvaliacao = false;
  }
}

// No iPhone a folha de compartilhar abre por cima do app, sem sair dele. No
// Android o app escolhido pode estar na frente quando a promessa resolve, e
// aí o pedido espera a volta.
function depoisDeEntregar(rid) {
  if (document.visibilityState === 'visible') talvezPedirAvaliacao(rid);
  else { entregueEm = Date.now(); entregueRid = rid; }
}

// O WhatsApp sempre tira o motorista do app: o pedido fica para a volta.
$('btn-whats').addEventListener('click', () => {
  if ($('btn-whats').getAttribute('href')) {
    entregueEm = Date.now();
    entregueRid = $('btn-compartilhar').dataset.rid;
  }
});

if (P().App) {
  P().App.addListener('resume', () => {
    const recente = Date.now() - entregueEm < JANELA_DEPOIS_DE_ENTREGAR;
    const rid = entregueRid;
    entregueEm = 0; entregueRid = '';
    if (recente) talvezPedirAvaliacao(rid);
  });
}

// ── Assinatura ─────────────────────────────────────────────────────────────
//
// As duas lojas exigem que a compra passe pela loja: Apple na Guideline 3.1.1,
// Google na politica de Pagamentos. Nao ha, e nao pode haver, link para
// assinar no site dentro do app.

// Id do motorista com que o SDK da loja foi configurado neste processo.
let comprasPara = '';

async function iniciarCompras() {
  const { Purchases } = P();
  const chave = chaveDaLoja();
  // Amarra a compra ao motorista: sem isto o webhook não sabe quem assinou.
  // O id vai JA no configure. Configurar sem ele e fazer logIn depois criava
  // um cliente anonimo ($RCAnonymousID) a cada instalacao, e o RevenueCat so
  // junta o primeiro a conta: reinstalacao, troca de aparelho, revisao das
  // lojas e teste deixavam clientes sobrando (99 para 65 motoristas em
  // 2026-10). Sem o id ainda nao configura: comprar exige estar logado, e a
  // tela de assinatura chama de novo. Nunca chamar o logOut do SDK ao sair
  // da conta — ele cria outro anonimo.
  const perfil = Guardado.get('motorista_id');
  if (!Purchases || !chave || !perfil) return false;
  if (comprasPara === perfil) return true;
  try {
    await Purchases.configure({ apiKey: chave, appUserID: perfil });
    comprasPara = perfil;
    return true;
  } catch (e) {
    return false;
  }
}

// Pacotes da oferta atual, pelo identificador do RevenueCat. O preco de cada
// um vem da loja, nunca escrito aqui: a Apple e o Google nao cobram o mesmo
// valor no anual, e a tela tem que dizer exatamente o que a folha de pagamento
// vai cobrar.
const ANUAL = '$rc_annual';
const MENSAL = '$rc_monthly';
let pacotesPro = {};
let planoEscolhido = MENSAL;
let escolhidoNaTela = false;   // o toque do motorista vale mais que o padrao

const assinaPeloServidor = () => ['pro', 'business'].includes(Guardado.get('plano'));

function emReais(valor, moeda) {
  try {
    return new Intl.NumberFormat('pt-BR', { style: 'currency', currency: moeda || 'BRL' }).format(valor);
  } catch {
    return `R$ ${Number(valor).toFixed(2).replace('.', ',')}`;
  }
}

// ── Vitrine dos planos (plano Gratis) ──────────────────────────────────────
// Pedido do Anderson (2026-11-14): os planos a vista para quem esta no Gratis,
// no inicio a cada abertura do app e na tela do recibo logo depois de cada
// "Gerar recibo". Faixa, e nao janela por cima: nada fica entre o motorista e
// o recibo que o passageiro esta esperando. Quem e Pro — pela loja, pelo site,
// pre-pago, cortesia ou mes de indicacao — nao ve: o servidor manda essas
// contas sem limite, e a loja e consultada para quem acabou de pagar e o
// servidor ainda nao soube. "Ver planos" abre a assinatura do proprio app
// (nada de site: Apple 3.1.1). O preco vem da loja, como na tela de
// assinatura; sem resposta dela, a vitrine fala do Pro sem numero.
const VITRINE_VOLTA_DEPOIS_MS = 30 * 60 * 1000;   // fora do app mais que isso = abriu de novo
let vitrineInicioFechada = false;   // "Agora não" no inicio: volta na proxima abertura
let vitrineReciboRid = '';          // o recibo recem-gerado que mostra a vitrine
let proPelaLoja = false;            // a loja ja disse que ele assina
let lojaConferidaParaVitrine = false;
let buscaDaVitrine = null;
let buscouVitrineEm = 0;
let foiParaOFundoEm = 0;
let sessaoRelidaEm = 0;             // ultima /api/sessao pedida pela volta ao app

function limiteDoGratis() {
  const limite = Number(Guardado.get('limite'));
  return Number.isInteger(limite) && limite > 0 ? limite : 0;
}

// Mes da cota no fuso do servidor (BR_TZ fixo em -03:00, app.py), e nao no do
// aparelho: e assim que o servidor zera a contagem no dia 1o.
const mesDaCota = () => new Date(Date.now() - 3 * 3600e3).toISOString().slice(0, 7);

// O 'usados' guardado e de um mes. Virou o mes sem sessao nova (sem sinal no
// dia 1o), a contagem e zero — e nao a do mes passado somando ate "7 de 6".
function usadosDoMes() {
  const mes = Guardado.get('usados_mes');
  return mes && mes !== mesDaCota() ? 0 : (Number(Guardado.get('usados')) || 0);
}

// Gratis = logado, o servidor diz Gratis e manda o limite do mes, e a loja
// nao disse que ele assina. Antes da primeira sessao (sem rede na primeira
// abertura) nao ha limite guardado, e a vitrine nao aparece.
const noGratis = () => !!token() && !assinaPeloServidor() && !proPelaLoja && limiteDoGratis() > 0;

// Pro para o caixa (os meses anteriores): o mesmo criterio da vitrine e da
// tela de assinatura. O servidor diz Pro (loja, site, pre-pago, cortesia, mes
// de indicacao), ou a loja ja disse que ele assina e o servidor ainda nao soube.
const ehPro = () => assinaPeloServidor() || proPelaLoja;

async function desenharVitrine(caixa) {
  const limite = limiteDoGratis();
  // O servidor conta o que ja subiu; o que esta na fila ainda vai contar.
  let naFila = 0;
  try { naFila = (await pendentes()).length; } catch { /* banco local com defeito: so o do servidor */ }
  const naConta = usadosDoMes() + naFila;   // pode passar do limite: o servidor recusa o excesso
  const usados = Math.min(naConta, limite);
  const uso = usados >= limite
    ? `Você usou os ${limite} recibos grátis deste mês`
    : `Plano Grátis: ${usados} de ${limite} recibos usados este mês`;
  caixa.querySelector('.vitrine-uso').textContent = uso;
  // Com o preco da loja, cada plano e um botao de assinar com o valor cobrado
  // em destaque. Sem preco nenhum, os botoes somem e fica "Ver planos": nao se
  // pede para assinar sem mostrar quanto custa.
  const anual = pacotesPro[ANUAL]?.product;
  const mensal = pacotesPro[MENSAL]?.product;
  const botaoAnual = caixa.querySelector('.vitrine-anual');
  const botaoMensal = caixa.querySelector('.vitrine-mensal');
  botaoAnual.hidden = !anual?.priceString;
  if (anual?.priceString) {
    botaoAnual.querySelector('.vitrine-preco').textContent = `${anual.priceString}/ano`;
    const porMes = anual.pricePerMonthString
      || (Number.isFinite(anual.price) ? emReais(anual.price / 12, anual.currencyCode) : '');
    botaoAnual.querySelector('.vitrine-nota').textContent = porMes ? `equivale a ${porMes}/mês` : '';
  }
  botaoMensal.hidden = !mensal?.priceString;
  if (mensal?.priceString) botaoMensal.querySelector('.vitrine-preco').textContent = `${mensal.priceString}/mês`;
  const comPreco = !botaoAnual.hidden || !botaoMensal.hidden;
  caixa.querySelector('.vitrine-compra').hidden = !comPreco;
  caixa.querySelector('.vitrine-ver').hidden = comPreco;
  caixa.querySelector('.vitrine-renovacao').textContent = 'Renova sozinho ao fim de cada período; cancele '
    + `quando quiser ${ehAndroid() ? 'pelo Google Play' : 'nos Ajustes do iPhone'}.`;
  return { usados, limite, naConta };
}

// Os botoes de assinar da vitrine abrem a tela de assinatura com o plano
// marcado e ja chamam a compra: a janela da loja sobe por cima dela. Se ele
// desistir ou o cartao for recusado, cai na tela de assinatura, com os dois
// planos, os termos e a dica de trocar o cartao — e "Agora não" volta para
// onde ele estava (o recibo, se veio do recibo).
function assinarPelaVitrine(plano, doRecibo) {
  vibrar('LIGHT');
  voltarDaAssinaturaParaRecibo = doRecibo;
  abrirAssinatura('');
  if (pacotesPro[plano]) { escolhidoNaTela = true; escolherPlano(plano); }
  $('btn-assinar').click();
}

async function mostrarVitrineDoInicio() {
  const caixa = $('vitrine-inicio');
  const vale = () => noGratis() && !vitrineInicioFechada && !$('tela-inicio').hidden;
  if (!vale()) { caixa.hidden = true; return; }
  await desenharVitrine(caixa);
  caixa.hidden = !vale();   // de novo depois do await: ele pode ter saido, assinado ou fechado
  carregarLojaParaVitrine();
}

// No recibo, a faixa inteira fica depois dos botoes de enviar, quase sempre
// abaixo da dobra (o recibo com QR ocupa a tela). Uma linha no topo avisa que
// ela existe e desce ate ela, sem empurrar o recibo que o passageiro le.
async function mostrarVitrineDoRecibo() {
  const caixa = $('vitrine-recibo');
  const atalho = $('vitrine-recibo-atalho');
  const vale = () => noGratis() && !!vitrineReciboRid && !$('tela-recibo').hidden
    && $('btn-compartilhar').dataset.rid === vitrineReciboRid;
  if (!vale()) { caixa.hidden = true; atalho.hidden = true; return; }
  const { usados, limite } = await desenharVitrine(caixa);
  // Curta, para caber numa linha e nao empurrar o QR.
  atalho.textContent = usados >= limite
    ? `Você usou os ${limite} grátis · Assinar o Pro ↓`
    : `Grátis: ${usados} de ${limite} este mês · Assinar o Pro ↓`;
  caixa.hidden = !vale();   // outro recibo pode ter aberto durante o await
  atalho.hidden = caixa.hidden;
  carregarLojaParaVitrine();
}

$('vitrine-recibo-atalho').addEventListener('click', () => {
  $('vitrine-recibo').scrollIntoView({ behavior: 'smooth', block: 'start' });
});

function atualizarVitrines() {
  // Virou Pro (servidor ou loja) com os planos cobrindo a tela: sai deles.
  if (!$('tela-vitrine').hidden && !noGratis()) fecharVitrineCheia();
  mostrarVitrineDoInicio();
  mostrarVitrineDoRecibo();
  // E o mesmo momento em que o plano muda: o Caixa aberto destrava (ou
  // trava) os meses anteriores sem esperar ele sair e voltar.
  redesenharCaixaAberto();
}

// Precos da loja e "ja assina?", em segundo plano, para a vitrine nao esperar
// o motorista abrir a assinatura. So depois de o SDK estar configurado para
// este motorista (iniciar() faz isso), uma busca por vez, e no maximo uma
// tentativa por minuto: sem loja (sem rede, versao web) a vitrine nao fica
// perguntando sem parar. Redesenha so quando algo mudou.
function carregarLojaParaVitrine() {
  const { Purchases } = P();
  const perfil = Guardado.get('motorista_id');
  const completa = lojaConferidaParaVitrine && Object.keys(pacotesPro).length > 0;
  if (!Purchases || !chaveDaLoja() || !perfil || comprasPara !== perfil || completa
      || buscaDaVitrine || Date.now() - buscouVitrineEm < 60000) return;
  buscouVitrineEm = Date.now();
  const geracao = geracaoDaSessao;
  buscaDaVitrine = (async () => {
    let mudou = false;
    if (!lojaConferidaParaVitrine) {
      try {
        const { customerInfo } = await Purchases.getCustomerInfo();
        if (geracao !== geracaoDaSessao) return false;   // outro motorista entrou
        lojaConferidaParaVitrine = true;
        if (customerInfo?.entitlements?.active?.pro && !proPelaLoja) { proPelaLoja = true; mudou = true; }
      } catch { /* sem resposta da loja: vale o servidor */ }
    }
    if (!Object.keys(pacotesPro).length) {
      try { await buscarPacotes(); mudou = mudou || Object.keys(pacotesPro).length > 0; } catch { /* fica sem preco */ }
    }
    return mudou;
  })().then((mudou) => { if (mudou) atualizarVitrines(); })
    .finally(() => { buscaDaVitrine = null; });
}

$('btn-vitrine-inicio-ver').addEventListener('click', () => {
  vibrar('LIGHT');
  voltarDaAssinaturaParaRecibo = false;
  abrirAssinatura('');
});
$('btn-vitrine-inicio-fechar').addEventListener('click', () => {
  vitrineInicioFechada = true;
  $('vitrine-inicio').hidden = true;
});
// Do recibo, "Agora não" na assinatura volta para o recibo: ele ainda pode
// precisar envia-lo ao passageiro.
$('btn-vitrine-recibo-ver').addEventListener('click', () => {
  vibrar('LIGHT');
  voltarDaAssinaturaParaRecibo = true;
  abrirAssinatura('');
});
$('btn-vitrine-recibo-fechar').addEventListener('click', () => {
  vitrineReciboRid = '';
  $('vitrine-recibo').hidden = true;
  $('vitrine-recibo-atalho').hidden = true;
});
// ── Vitrine em tela cheia ──────────────────────────────────────────────────
// Pedido do Anderson (2026-11-14): no Gratis, os planos cobrem a tela ao abrir
// o app (uma vez por abertura) e depois de cada "Gerar recibo"; tres botoes,
// com "Agora não" por ultimo. So com o preco da loja na mao: sem ele a tela
// nao serviria para assinar, e fica a faixa com "Ver planos". Depois dela, a
// faixa nao aparece de novo no mesmo momento (ele acabou de ver os planos).
let vitrineCheiaOrigem = '';            // 'abertura' ou 'recibo'
let vitrineCheiaNestaAbertura = false;  // a da abertura ja apareceu nesta abertura

const temPrecoDaLoja = () => !!(pacotesPro[ANUAL]?.product?.priceString
  || pacotesPro[MENSAL]?.product?.priceString);

async function mostrarVitrineCheia(origem, rid = '') {
  if (!noGratis() || !temPrecoDaLoja()) return false;
  const { limite, naConta } = await desenharVitrine($('vitrine-cheia'));
  // Recibo alem da cota, com sinal: o servidor vai recusar e a assinatura abre
  // sozinha com o motivo ("ficou sem QR"). Duas telas de venda seguidas para o
  // mesmo recibo, nao: fica so a que explica.
  if (origem === 'recibo' && naConta > limite && await temRede()) return false;
  // De novo depois do await: ele pode ter saido da tela, assinado ou trocado de recibo.
  const aindaVale = noGratis() && (origem === 'recibo'
    ? !$('tela-recibo').hidden && $('btn-compartilhar').dataset.rid === rid
    : !$('tela-inicio').hidden);
  if (!aindaVale) return false;
  vitrineCheiaOrigem = origem;
  if (origem === 'recibo') {
    vitrineReciboRid = '';                 // sem faixa nem atalho quando ele voltar ao recibo
    $('vitrine-recibo').hidden = true; $('vitrine-recibo-atalho').hidden = true;
  } else {
    vitrineInicioFechada = true;           // nem faixa no inicio, nesta abertura
    $('vitrine-inicio').hidden = true;
  }
  vitrineCheiaMostradaEm = performance.now();
  mostrar('tela-vitrine');
  return true;
}

// "Agora não" (e o voltar do Android): de volta ao recibo que ele ainda
// precisa enviar, ou ao inicio.
function fecharVitrineCheia() {
  const origem = vitrineCheiaOrigem;
  vitrineCheiaOrigem = '';
  if (origem === 'recibo') {
    mostrar('tela-recibo');
    redesenharReciboAberto();   // pode ter subido enquanto os planos estavam na tela
    return;
  }
  irParaInicio();
}

// Ao abrir o app: espera os precos da loja (ate ~3 s) e so cobre a tela se ele
// ainda esta no inicio, sem ter comecado outra coisa.
// Ultimo toque na tela, qualquer um: a tela cheia da abertura nao cobre o app
// de quem ja comecou a usar.
let ultimoToqueEm = 0;
document.addEventListener('pointerdown', () => { ultimoToqueEm = performance.now(); }, true);

// `desde`: quando a tela que ela cobriria apareceu (o inicio, na abertura; o
// app, na volta). Com corrida aberta nao cobre (ele abriu para encerrar a
// corrida, com o passageiro no carro): fica a faixa, e a tela cheia volta na
// proxima abertura sem corrida.
async function abrirVitrineAoAbrir(desde = performance.now()) {
  if (vitrineCheiaNestaAbertura || !noGratis() || corridaAtual()) return;
  const geracao = geracaoDaSessao;
  for (let i = 0; i < 15 && !temPrecoDaLoja(); i++) await new Promise((ok) => setTimeout(ok, 200));
  if (geracao !== geracaoDaSessao || vitrineCheiaNestaAbertura || corridaAtual()) return;
  // Ja tocou em alguma coisa: esta trabalhando. A tela cheia chegando por
  // baixo do dedo virava compra sem querer ("Fazer corrida" sob o anual).
  if (ultimoToqueEm > desde) return;
  // Voltou com um recibo na tela (talvez ainda nao enviado): cobre o recibo, e
  // "Agora não" volta para ele, em vez de tira-lo de la.
  const rid = $('tela-recibo').hidden ? '' : $('btn-compartilhar').dataset.rid;
  if (!rid && $('tela-inicio').hidden) return;
  if (await mostrarVitrineCheia(rid ? 'recibo' : 'abertura', rid)) vitrineCheiaNestaAbertura = true;
}

// Os primeiros instantes da tela cheia nao valem toque do dedo: o toque que
// chega nessa hora foi mirado na tela de baixo, que ela acabou de cobrir.
let vitrineCheiaMostradaEm = -Infinity;
const vitrineCheiaRecemAberta = () => performance.now() - vitrineCheiaMostradaEm < 800;
$('vitrine-cheia').addEventListener('click', (e) => {
  if (e.isTrusted && vitrineCheiaRecemAberta()) { e.preventDefault(); e.stopPropagation(); }
}, true);
$('btn-vitrine-cheia-fechar-topo').addEventListener('click', fecharVitrineCheia);

$('btn-vitrine-cheia-anual').addEventListener('click', () => assinarPelaVitrine(ANUAL, vitrineCheiaOrigem === 'recibo'));
$('btn-vitrine-cheia-mensal').addEventListener('click', () => assinarPelaVitrine(MENSAL, vitrineCheiaOrigem === 'recibo'));
$('btn-vitrine-cheia-fechar').addEventListener('click', fecharVitrineCheia);
$('btn-vitrine-cheia-ver').addEventListener('click', () => {
  voltarDaAssinaturaParaRecibo = vitrineCheiaOrigem === 'recibo';
  abrirAssinatura('');
});

$('btn-vitrine-inicio-anual').addEventListener('click', () => assinarPelaVitrine(ANUAL, false));
$('btn-vitrine-inicio-mensal').addEventListener('click', () => assinarPelaVitrine(MENSAL, false));
$('btn-vitrine-recibo-anual').addEventListener('click', () => assinarPelaVitrine(ANUAL, true));
$('btn-vitrine-recibo-mensal').addEventListener('click', () => assinarPelaVitrine(MENSAL, true));

// "Toda vez que abrir o app": trocar rapido para o WhatsApp ou o Waze nao e
// abrir de novo; voltar depois de meia hora fora, e. Ai a vitrine fechada com
// "Agora não" volta.
//
// E o plano pode ter mudado com o app no fundo: pagou no site ou por Pix,
// ganhou o mes da indicacao, cortesia do painel. Sem reler a sessao, a vitrine
// continuava oferecendo a loja a quem ja e Pro (e cobraria de novo). Rele no
// maximo uma vez por minuto: ele vai e volta do WhatsApp a cada recibo.
if (P().App) {
  P().App.addListener('pause', () => { foiParaOFundoEm = Date.now(); });
  P().App.addListener('resume', async () => {
    const desde = performance.now();
    const voltouDepoisDeUmTempo = foiParaOFundoEm && Date.now() - foiParaOFundoEm > VITRINE_VOLTA_DEPOIS_MS;
    foiParaOFundoEm = 0;
    if (voltouDepoisDeUmTempo) {
      vitrineInicioFechada = false;
      vitrineCheiaNestaAbertura = false;   // e uma abertura nova: a tela cheia volta
      // Depois de meia hora fora, quem estava no historico volta ao inicio,
      // como numa abertura do zero. O recibo fica (pode nao ter sido enviado: a
      // tela cheia o cobre e "Agora não" volta a ele). Formulario, corrida,
      // perfil e assinatura ficam como estavam: podem ter coisa digitada.
      if (noGratis() && !$('tela-historico').hidden) irParaInicio();
    }
    if (token() && Date.now() - sessaoRelidaEm > 60000) {
      sessaoRelidaEm = Date.now();
      if (await atualizarSessao()) {   // ja redesenha as vitrines
        if (voltouDepoisDeUmTempo) abrirVitrineAoAbrir(desde);   // sem esperar a fila
        // A sessao pode ter devolvido a fila o recusado por cota (virou Pro,
        // virou o mes) ou o sem nome; o ouvinte da fila olhou antes disso.
        await sincronizar({ semTelaDoPro: true });
        atualizarAvisoFila();
        redesenharReciboAberto();
        return;
      }
    }
    if (voltouDepoisDeUmTempo) { atualizarVitrines(); abrirVitrineAoAbrir(desde); }
  });
}

function escolherPlano(id) {
  planoEscolhido = id;
  $('plano-anual').setAttribute('aria-checked', String(id === ANUAL));
  $('plano-mensal').setAttribute('aria-checked', String(id === MENSAL));
  // Durante a compra o botao diz "Aguarde…": os planos que chegam da loja no
  // meio da espera nao trocam o texto (o finally da compra redesenha).
  if (comprando) return;
  // Sem o pacote da loja nao ha preco na tela: o botao carrega, nao assina.
  $('btn-assinar').textContent = !pacotesPro[id] ? 'Carregar os planos'
    : id === ANUAL ? 'Assinar o plano anual' : 'Assinar o plano mensal';
}

function mostrarPlanos() {
  const anual = pacotesPro[ANUAL]?.product;
  const mensal = pacotesPro[MENSAL]?.product;
  // Sem resposta da loja, nada de numero escrito aqui (moeda e valor sao os da
  // loja do motorista): so o aviso, e o botao vira "Carregar os planos".
  $('preco-mensal').textContent = mensal?.priceString ? `${mensal.priceString}/mês` : 'Preço ainda não carregado';

  // Sem o anual na resposta da loja (ainda em analise, ou sem rede na primeira
  // abertura), a tela fica so com o mensal — nunca com um preco inventado.
  $('plano-anual').hidden = !anual;
  if (anual) {
    $('preco-anual').textContent = `${anual.priceString}/ano`;
    const porMes = anual.pricePerMonthString || emReais(anual.price / 12, anual.currencyCode);
    $('nota-anual').textContent = `Cobrado uma vez por ano · equivale a ${porMes}/mês`;
    const economia = mensal?.price ? Math.round((1 - anual.price / (mensal.price * 12)) * 100) : 0;
    $('selo-anual').textContent = `economize ${economia}%`;
    $('selo-anual').hidden = economia < 5;
  }

  if (!escolhidoNaTela) escolherPlano(anual ? ANUAL : MENSAL);
  // Sempre redesenha o botao: o texto depende de o plano ter chegado da loja.
  else escolherPlano(!pacotesPro[planoEscolhido] && Object.keys(pacotesPro).length ? MENSAL : planoEscolhido);
}

async function buscarPacotes() {
  const { Purchases } = P();
  const ofertas = await Purchases.getOfferings();
  const lista = ofertas?.current?.availablePackages || [];
  pacotesPro = Object.fromEntries(lista.map((p) => [p.identifier, p]));
  mostrarPlanos();
}

// Quem ja assina ve "ativa" e o link da loja, em vez de outra compra. Vale o
// servidor OU a loja: logo depois de pagar, o webhook pode nao ter chegado
// ainda, e o servidor continua dizendo Gratis por alguns segundos.
function mostrarAssinaturaAtiva(link) {
  $('pro-ativo').hidden = false;
  $('planos-pro').hidden = true;
  $('btn-assinar').hidden = true;
  if (link) { $('link-gerenciar').href = link; $('link-gerenciar').hidden = false; }
}

async function conferirNaLoja() {
  const { Purchases } = P();
  if (!Purchases || !chaveDaLoja()) return;
  const geracao = geracaoDaSessao;   // a resposta da loja e deste motorista
  // Se o id do motorista ainda nao existia quando o app abriu, configura agora.
  if (!(await iniciarCompras())) return;
  try {
    const { customerInfo } = await Purchases.getCustomerInfo();
    if (geracao !== geracaoDaSessao) return;
    // A loja e quem sabe da assinatura da loja, nos dois sentidos: diz que ele
    // assina, a vitrine some sem esperar o servidor; diz que nao assina mais
    // (venceu com o app aberto), o "ja assina" guardado deixa de valer.
    const assinaNaLoja = !!customerInfo?.entitlements?.active?.pro;
    lojaConferidaParaVitrine = true;
    if (assinaNaLoja !== proPelaLoja) { proPelaLoja = assinaNaLoja; atualizarVitrines(); }
    if (assinaNaLoja || assinaPeloServidor()) {
      mostrarAssinaturaAtiva(customerInfo?.managementURL || '');
      return;
    }
    // A tela abriu como "ativa" pelo guardado e a loja desmentiu: os planos voltam.
    if (!$('tela-assinatura').hidden && $('btn-assinar').hidden) {
      $('pro-ativo').hidden = true; $('planos-pro').hidden = false; $('btn-assinar').hidden = false;
    }
  } catch { /* sem resposta da loja: segue o que o servidor disse */ }
  try { await buscarPacotes(); } catch { /* o toque em Assinar tenta de novo e mostra o motivo */ }
}

function abrirAssinatura(motivo) {
  $('motivo-pro').textContent = motivo || '';
  $('erro-pro').hidden = true;
  $('aviso-pro').hidden = true;
  $('link-gerenciar').hidden = true;
  escolhidoNaTela = false;

  // Vale tambem o que a loja ja disse (comprou e o servidor ainda nao soube):
  // mostrar os planos de novo seria convidar a uma segunda cobranca.
  const jaAssina = assinaPeloServidor() || proPelaLoja;
  $('pro-ativo').hidden = !jaAssina;
  // Pro pre-pago (anual ou mes de indicacao) tem data de fim; assinatura, nao.
  // Quem assinou pelo site gerencia la: a loja nao conhece essa assinatura,
  // e "Gerenciar assinatura" apontaria para uma lista vazia. Sem link para o
  // site de proposito (Apple 3.1.1): so a explicacao.
  const fimPro = Guardado.get('pro_until');
  const peloSite = Guardado.get('origem_assinatura') === 'stripe';
  $('pro-ativo-texto').textContent = jaAssina && fimPro
    ? `Seu Pro vale até ${new Date(fimPro).toLocaleDateString('pt-BR')}. Depois disso, é só assinar por aqui.`
    : jaAssina && peloSite
      ? 'Sua assinatura Pro está ativa. Ela foi feita pelo site: para alterar ou cancelar, entre no site com a sua conta.'
      : 'Sua assinatura Pro está ativa.';
  $('planos-pro').hidden = jaAssina;
  $('btn-assinar').hidden = jaAssina;
  mostrarPlanos();

  // No Android a assinatura se cancela pelo Google Play, nao pelos Ajustes.
  const onde = plataforma() === 'android' ? 'pelo Google Play' : 'pelos Ajustes do aparelho';
  $('aviso-renovacao').textContent = 'Renova automaticamente ao fim de cada período, mensal ou '
    + `anual. Cancele quando quiser ${onde}, até 24 h antes da próxima cobrança.`;
  mostrar('tela-assinatura');
  conferirNaLoja();
}

$('plano-anual').addEventListener('click', () => { escolhidoNaTela = true; escolherPlano(ANUAL); });
$('plano-mensal').addEventListener('click', () => { escolhidoNaTela = true; escolherPlano(MENSAL); });

// A tela de assinatura tambem abre sozinha no 402. Este botao existe para o
// caso em que ninguem bateu no limite ainda: sem ele a analise da Apple nao
// tem como chegar na compra, e assinante nenhum tem como restaurar.
$('btn-pro').addEventListener('click', () => {
  voltarDaAssinaturaParaRecibo = false;   // pelo menu, volta para a tela de trabalho
  abrirAssinatura('');
});

// A recusa por limite e a vitrine do recibo abrem esta tela por cima do recibo
// recem-emitido. Voltar ao formulario escondia o aviso de que o recibo ficou
// sem QR — e o recibo que o passageiro ainda espera. Vale para "Agora não",
// para o voltar do Android e para depois da compra.
function sairDaAssinatura() {
  const paraRecibo = voltarDaAssinaturaParaRecibo;
  voltarDaAssinaturaParaRecibo = false;
  // Depois de uma compra (espera longa na loja) ele pode ja ter saido da tela.
  if ($('tela-assinatura').hidden) return;
  if (paraRecibo) { mostrar('tela-recibo'); mostrarVitrineDoRecibo(); return; }
  voltarParaBase();
}

// O servidor so sabe do Pro pelo aviso da loja (webhook), que chega segundos
// depois da compra. Ate la a /api/sessao ainda diz Gratis, e o recibo recusado
// por limite nao volta para a fila — o motorista voltava ao recibo pago e sem
// QR. Pergunta de novo algumas vezes; quando o servidor confirmar, a fila sobe
// e o recibo aberto ganha o link e o QR. Outra sessao no meio: para.
async function esperarProNoServidor() {
  const geracao = geracaoDaSessao;
  for (const ms of [0, 2000, 5000, 15000, 30000]) {
    if (ms) await new Promise((ok) => setTimeout(ok, ms));
    if (geracao !== geracaoDaSessao) return;
    await atualizarSessao();
    if (assinaPeloServidor()) break;
  }
  if (geracao !== geracaoDaSessao) return;
  await sincronizar();
  atualizarAvisoFila();
  redesenharReciboAberto();
}

$('btn-fechar-pro').addEventListener('click', sairDaAssinatura);

// "Nao foi possivel concluir a compra" era tudo que aparecia, para qualquer
// causa: produto que a loja nao devolveu, contrato pendente, aparelho sem conta
// de teste, rede caida. Sem o motivo na tela, o motorista repete o toque e eu
// fico adivinhando. Agora o app diz o que deu, e guarda o codigo tecnico junto
// — feio, mas e o que permite consertar em vez de chutar.
// As frases sao para o motorista, nao para mim: as primeiras falavam do
// contrato de "apps pagos" (coisa do console da Apple) e culpavam a loja quando
// o problema era o cartao. O codigo tecnico continua entre parenteses, no fim.
const SUPORTE = 'suporte@recibotaxi.com.br';
const ehAndroid = () => plataforma() === 'android';
// O motorista le "App Store" no iPhone e "Google Play" no Android: a loja
// errada faz a instrucao nao bater com o que ele tem na mao. E com o artigo
// certo: "o Google Play", "a App Store".
const aLoja = () => (ehAndroid() ? 'O Google Play' : 'A App Store');
const daLoja = () => (ehAndroid() ? 'do Google Play' : 'da App Store');

// No Android, a recusa do cartao aparece DENTRO da janela do Google Play, que
// deixa trocar de cartao ali mesmo; quando o motorista fecha a janela, o app
// recebe so "cancelado" (caso de 2026-11-14: "não consigo pagar pelo Google
// Pay"). No iPhone, a forma de pagamento mora nos Ajustes, na conta Apple.
const dicaDePagamentoRecusado = () => (ehAndroid()
  ? 'Se o cartão foi recusado, toque em assinar de novo e, na janela do Google Play, '
    + 'toque na forma de pagamento para escolher outro cartão ou adicionar um novo.'
  : 'Se o pagamento foi recusado, confira a forma de pagamento da sua conta Apple '
    + 'nos Ajustes do iPhone e tente de novo.');

const motivosDeCompra = () => ({
  PRODUCT_NOT_AVAILABLE_FOR_PURCHASE:
    `${aLoja()} não liberou a assinatura para esta conta agora. Tente mais tarde; `
    + `se continuar, fale com o suporte: ${SUPORTE}.`,
  CONFIGURATION_ERROR:
    `Não conseguimos carregar os planos ${daLoja()} agora. Confira a internet e `
    + `tente de novo; se continuar, fale com o suporte: ${SUPORTE}.`,
  OFFLINE_CONNECTION_ERROR: 'Sem conexão. Tente com sinal melhor.',
  NETWORK_ERROR: 'A loja não respondeu. Confira a internet e tente de novo em instantes.',
  STORE_PROBLEM_ERROR:
    `${aLoja()} não concluiu a compra. ${dicaDePagamentoRecusado()} `
    + 'Se não foi isso, tente de novo em instantes.',
  PURCHASE_NOT_ALLOWED_ERROR: ehAndroid()
    ? 'O Google Play deste celular não está aceitando compras. Confira se você entrou com a '
      + 'sua conta Google na Play Store e se ela está atualizada.'
    : 'Este iPhone não permite compras. Veja as restrições de compra nos Ajustes.',
  PAYMENT_PENDING_ERROR: 'A compra ficou pendente de aprovação. Aguarde a confirmação.',
  PRODUCT_ALREADY_PURCHASED_ERROR:
    `${ehAndroid() ? 'Sua conta Google' : 'Sua conta Apple'} já tem esta assinatura. Toque em "Restaurar compra" `
    + 'para ativá-la aqui.',
  RECEIPT_ALREADY_IN_USE_ERROR: 'Esta compra já está em outra conta.',
  OPERATION_ALREADY_IN_PROGRESS_ERROR: 'A compra já está em andamento. Aguarde a janela da loja.',
  INVALID_APP_USER_ID: 'Sessão inconsistente. Saia e entre de novo.',
});

// O plugin do RevenueCat devolve o codigo como NUMERO em texto ("23"), nao o
// nome. Descobri no aparelho: a tela mostrou "(23)" e nenhuma frase, porque a
// tabela so conhecia os nomes. Traduz o numero antes de procurar.
const NOME_DO_CODIGO_RC = {
  '1': 'PURCHASE_CANCELLED_ERROR',
  '2': 'STORE_PROBLEM_ERROR', '3': 'PURCHASE_NOT_ALLOWED_ERROR',
  '5': 'PRODUCT_NOT_AVAILABLE_FOR_PURCHASE', '6': 'PRODUCT_ALREADY_PURCHASED_ERROR',
  '7': 'RECEIPT_ALREADY_IN_USE_ERROR',
  '10': 'NETWORK_ERROR', '14': 'INVALID_APP_USER_ID', '15': 'OPERATION_ALREADY_IN_PROGRESS_ERROR',
  '20': 'PAYMENT_PENDING_ERROR', '23': 'CONFIGURATION_ERROR', '35': 'OFFLINE_CONNECTION_ERROR',
};

function mostrarErroDeCompra(erro, e) {
  const bruto = String(e?.code ?? e?.errorCode ?? '');
  const codigo = NOME_DO_CODIGO_RC[bruto] || bruto;
  const mensagem = String(e?.message || '');
  const base = motivosDeCompra()[codigo]
    || (mensagem.includes('sem oferta')
      ? `${aLoja()} não devolveu os planos agora. Confira a internet e tente de novo; `
        + `se continuar, fale com o suporte: ${SUPORTE}.`
      : mensagem.includes('sem conta')
        ? 'Não deu para carregar a sua conta agora. Confira a internet e tente de novo.'
        : `Não foi possível concluir a compra. Tente de novo; se continuar, fale com o suporte: ${SUPORTE}.`);
  erro.textContent = `${base}${codigo ? ` (${codigo}${bruto !== codigo ? ' ' + bruto : ''})` : ''}`;
  erro.hidden = false;
  if (erro.isConnected) erro.scrollIntoView({ block: 'nearest' });   // fica abaixo dos botoes
}

// Trava do botao enquanto a compra anda: um segundo toque com a janela da loja
// abrindo virava "Não foi possível concluir a compra. (15)", como se a compra
// tivesse falhado.
let comprando = false;

$('btn-assinar').addEventListener('click', async () => {
  if (comprando) return;
  const erro = $('erro-pro');
  const aviso = $('aviso-pro');
  erro.hidden = true;
  aviso.hidden = true;
  const { Purchases } = P();
  if (!Purchases || !chaveDaLoja()) {
    erro.textContent = 'Assinatura ainda não disponível nesta versão.';
    erro.hidden = false;
    return;
  }
  comprando = true;
  $('btn-assinar').disabled = true;
  $('btn-assinar').textContent = 'Aguarde…';
  // O toque confirma o plano que esta marcado na tela, e e ESSE que vai para a
  // loja: um 402 de outra passada durante as esperas abaixo reabre a tela e
  // remarca o anual, e o toque no mensal virava compra do anual.
  escolhidoNaTela = true;
  const plano = planoEscolhido;
  // Ele pode desistir durante as esperas ("Agora não", voltar) ou outra conta
  // entrar: dai em diante nada de abrir a loja nem de mudar de tela.
  const geracao = geracaoDaSessao;
  const saidas = saidasDaAssinatura;
  const aindaAqui = () => geracao === geracaoDaSessao && !!token() && !$('tela-assinatura').hidden
    && saidasDaAssinatura === saidas;
  try {
    // Antes de cobrar, o plano de agora: ele pode ter virado Pro fora do app
    // (site, Pix, indicacao, cortesia) com o plano velho guardado, e pagaria de
    // novo na loja. A conta recem-criada tambem ganha aqui o id do motorista,
    // sem o qual o SDK da loja nao esta configurado (a compra falhava sem
    // codigo nem motivo). Com sinal fraco a resposta pode nao vir: em 5 s
    // segue com o que esta guardado.
    const sessao = await Promise.race([atualizarSessao(), new Promise((ok) => setTimeout(() => ok(null), 5000))]);
    if (!aindaAqui()) return;
    if (sessao && assinaPeloServidor()) {
      abrirAssinatura('');   // mostra "ativa"
      // Os recusados por cota que a sessao devolveu a fila sobem agora.
      sincronizar({ semTelaDoPro: true }).then(() => { atualizarAvisoFila(); redesenharReciboAberto(); });
      return;
    }
    if (!(await iniciarCompras())) throw new Error('sem conta configurada');
    // Sem o preco na tela nao se cobra (Apple 3.1.2): o toque so carrega os
    // planos, e a compra fica para o proximo, com o valor a vista. A busca aqui
    // tambem faz o erro de verdade (sem conexao, produto que a loja nao
    // devolveu) chegar na tela com o motivo.
    if (!pacotesPro[plano]) {
      await buscarPacotes();
      if (!pacotesPro[plano]) throw new Error('sem oferta configurada');
      return;
    }
    // Quem ja assina pela loja nao compra de novo: no Google Play o mensal e o
    // anual sao assinaturas separadas (seriam duas cobrancas), e o servidor e o
    // ultimo a saber. Sem resposta da loja, a compra abaixo diz o motivo.
    let naLoja = null;
    try { ({ customerInfo: naLoja } = await Purchases.getCustomerInfo()); } catch { /* segue */ }
    if (!aindaAqui()) return;
    // A resposta de agora vale mais que a guardada: quem deixou de assinar com
    // o app aberto pode assinar de novo. Sem resposta, vale a guardada.
    const assinaNaLoja = naLoja ? !!naLoja.entitlements?.active?.pro : proPelaLoja;
    if (assinaNaLoja !== proPelaLoja) { proPelaLoja = assinaNaLoja; atualizarVitrines(); }
    if (assinaNaLoja) {
      lojaConferidaParaVitrine = true;
      mostrarAssinaturaAtiva(naLoja?.managementURL || '');
      return;
    }
    // Pelo identificador, nao pela posicao: o pacote e exatamente o do toque.
    const r = await Purchases.purchasePackage({ aPackage: pacotesPro[plano] });
    const virou = !!r?.customerInfo?.entitlements?.active?.pro;
    // A sessao caiu (ou outro motorista entrou) com a janela da loja aberta: o
    // "ja assina" e de quem pagou, nao de quem esta no aparelho agora.
    if (geracao !== geracaoDaSessao) return;
    if (virou) {
      vibrar('HEAVY');
      proPelaLoja = true;   // a vitrine some ja, antes de o webhook chegar ao servidor
      atualizarVitrines();
      sairDaAssinatura();
      esperarProNoServidor();   // o que a cota segurava sobe quando o servidor souber
    }
  } catch (e) {
    // Cancelar não é erro: o motorista fechou a folha de pagamento. Mas é também
    // como a folha termina depois de um cartão recusado. Em silêncio, ele não
    // sabia que podia trocar de cartão ali mesmo: fica uma dica, sem vermelho.
    const nome = NOME_DO_CODIGO_RC[String(e?.code ?? '')] || String(e?.code ?? '');
    if (nome === 'PURCHASE_CANCELLED_ERROR' || /cancel/i.test(e?.message || '')) {
      aviso.textContent = `Compra não concluída. ${dicaDePagamentoRecusado()}`;
      aviso.hidden = false;
      aviso.scrollIntoView({ block: 'nearest' });   // fica abaixo dos botoes
      return;
    }
    mostrarErroDeCompra(erro, e);
  } finally {
    comprando = false;
    $('btn-assinar').disabled = false;
    escolherPlano(planoEscolhido);   // o texto do botao volta ao do plano marcado
  }
});

// Obrigatório pela Apple: quem trocou de aparelho precisa recuperar o que pagou.
$('btn-restaurar').addEventListener('click', async () => {
  const erro = $('erro-pro');
  erro.hidden = true;
  $('aviso-pro').hidden = true;
  const { Purchases } = P();
  if (!Purchases) return;
  const geracao = geracaoDaSessao;
  try {
    const r = await Purchases.restorePurchases();
    if (geracao !== geracaoDaSessao) return;   // outra sessao: nao e dela
    if (r?.customerInfo?.entitlements?.active?.pro) {
      proPelaLoja = true;
      atualizarVitrines();
      sairDaAssinatura();
      esperarProNoServidor();
    } else {
      erro.textContent = 'Nenhuma assinatura ativa encontrada nesta conta.';
      erro.hidden = false;
    }
  } catch (e) {
    mostrarErroDeCompra(erro, e);
  }
});

// Chamada tanto pelo botao quanto quando o servidor recusa em definitivo.
// Antes, sessao morta nao levava a lugar nenhum: o app ficava na tela de
// emitir aceitando recibo que nunca subiria.
function encerrarSessao() {
  novaGeracaoDaSessao();   // renovacao ou passada em voo nao regrava nada daqui em diante
  tentativasAdiadas = 0;
  limparPerfil();
  if (sincronizacaoAgendada) { clearTimeout(sincronizacaoAgendada); sincronizacaoAgendada = null; }
  clearTimeout(envioDoCaixaAgendado); envioDoCaixaAgendado = null;
  clearTimeout(caixaReagendado); caixaReagendado = null; tentativasDoCaixa = 0;
  Guardado.del('access_token'); Guardado.del('refresh_token');
  Guardado.del('motorista'); Guardado.del('motorista_id');
  Guardado.del('plano'); Guardado.del('limite'); Guardado.del('usados');
  Guardado.del('codigo_indicacao'); Guardado.del('link_indicacao'); Guardado.del('pro_until');
  Guardado.del('cupom_indicacao'); Guardado.del('origem_assinatura');
  // O logo era de quem saiu. As imagens que nenhum recibo do aparelho usa
  // somem; as dos recibos que ficam (a fila nao e apagada) continuam.
  Guardado.del('logo_atual'); Guardado.del('logo_estado'); Guardado.del('logo_previa');
  apagarLogosSemUso().catch(() => {});
  ['moeda', 'moeda_simbolo', 'moeda_casas', 'pais', 'ddi'].forEach((k) => Guardado.del(k));
  aplicarMoedaNaTela();
  // A vitrine e o "ja assina" eram do motorista que saiu. A busca da loja
  // tambem: a dele, se ainda estiver andando, e descartada pela geracao.
  Guardado.del('usados_mes');
  proPelaLoja = false; lojaConferidaParaVitrine = false; buscouVitrineEm = 0; buscaDaVitrine = null;
  sessaoRelidaEm = 0; vitrineCheiaNestaAbertura = false; vitrineCheiaOrigem = '';
  vitrineInicioFechada = false; vitrineReciboRid = ''; voltarDaAssinaturaParaRecibo = false;
  $('vitrine-inicio').hidden = true; $('vitrine-recibo').hidden = true; $('vitrine-recibo-atalho').hidden = true;
  // O Caixa da tela era de quem saiu: o proximo abre no dia de hoje, sem o
  // lancamento aberto nem a confirmacao da corrida do outro.
  diaDoCaixa = ''; diaDesenhado = ''; mesDoCaixa = ''; ultimoDiaDoCaixa = ''; lancamentoAberto = null; confirmacaoDoInicio = null;
  // Os valores voltam a se cobrir, nas telas escondidas tambem (quem entrar,
  // ou ele mesmo de novo, abre o olho), e as leituras guardadas para o olho
  // eram de quem saiu.
  aplicarOlho(false);
  cartaoDoInicio = null; caixaNaTela = null; mesNaTela = null;
  // A corrida aberta FICA. Esta funcao tambem roda sozinha quando a sessao
  // morre (401 no meio da corrida), e apagar aqui perdia a corrida do
  // motorista que so precisava entrar de novo. Quem protege o aparelho
  // dividido e corridaAtual(): corrida de outro motorista nao aparece.
  limparRascunhoDaCorrida();
  fecharMenu();
  atualizarCabecalho();
  mostrar('tela-login');
}

// Recibo recusado por cota ficava recusado para sempre. Era de proposito —
// reenviar direto seria bater no teto em laco — mas cota e coisa que muda:
// vira o mes, o motorista assina, o limite do plano sobe. Quando o servidor
// diz que ha espaco, os recusados voltam para a fila e sobem na proxima
// sincronizacao. Sem isto, subir o limite nao destravava recibo nenhum.
async function reabrirRecusadosPorCota(sessao) {
  const haEspaco = sessao.limite_mensal == null || sessao.usados_no_mes < sessao.limite_mensal;
  if (!haEspaco) return 0;
  // So quantos cabem: com uma vaga e cinco recusados, reabrir os cinco
  // mandava os cinco, quatro voltavam com 402 e a tela do Pro abria de novo
  // sem o motorista ter feito nada. Do mais antigo para o mais novo, como a
  // fila; o resto espera a proxima vaga.
  // Descontando o que ja esta na fila: o servidor so conta o que gravou, e
  // os pendentes (emitidos sem sinal, ou reabertos por uma chamada anterior
  // desta mesma funcao) vao ocupar vaga antes dos recusados antigos.
  const lista = await listarRecibos();
  const naFila = lista.filter((r) => r.pendente).length;
  const vagas = sessao.limite_mensal == null ? Infinity
    : Math.max(0, sessao.limite_mensal - sessao.usados_no_mes - naFila);
  const recusados = lista.filter((r) => r.recusado === 'limite_mensal').reverse().slice(0, vagas);
  for (const r of recusados) {
    const { recusado, ...resto } = r;
    await salvarRecibo({ ...resto, pendente: true });
  }
  return recusados.length;
}

// Recibo sem nome recusado por um servidor anterior ao nome opcional (build
// novo antes do deploy, ou deploy desfeito). Volta para a fila so quando o
// servidor diz que aceita: sem o sinal, seria recusado de novo.
async function reabrirRecusadosSemNome(sessao) {
  if (sessao.passageiro_opcional !== true) return 0;
  const recusados = (await listarRecibos()).filter((r) => r.recusado === 'campos_obrigatorios'
    && !r.dados.passageiro && r.dados.data && r.dados.origem && r.dados.destino);
  for (const r of recusados) {
    const { recusado, ...resto } = r;
    await salvarRecibo({ ...resto, pendente: true });
  }
  return recusados.length;
}

async function atualizarSessao() {
  const geracao = geracaoDaSessao;
  try {
    const r = await api('/api/sessao');
    // "Sair" (ou outro login) enquanto a resposta vinha: ela e de outra sessao.
    if (geracao !== geracaoDaSessao) return null;
    if (r.status === 401) { encerrarSessao(); return null; }
    if (!r.ok) return null;
    const s = await r.json();
    if (geracao !== geracaoDaSessao) return null;
    // Os dois e-mails valem para este id: o digitado no login (pode ser o
    // antigo, se ele trocou no site) e o que o servidor diz agora.
    registrarIdentidade(s.id, (Guardado.get('motorista') || {}).email);
    registrarIdentidade(s.id, (s.motorista || {}).email);
    Guardado.set('motorista', s.motorista);
    Guardado.set('motorista_id', s.id);
    marcarDonoDaCorrida();
    Guardado.set('plano', s.plano);
    Guardado.set('limite', s.limite_mensal);
    Guardado.set('usados', s.usados_no_mes);
    Guardado.set('usados_mes', mesDaCota());   // de que mes e essa contagem
    contagensDoServidor++;
    // Codigo de indicacao e fim do Pro pre-pago: guardados para a tela de
    // indicar e a de assinatura funcionarem sem sinal.
    Guardado.set('codigo_indicacao', s.codigo_indicacao || '');
    Guardado.set('link_indicacao', s.link_indicacao || '');
    Guardado.set('pro_until', s.pro_until || '');
    Guardado.set('origem_assinatura', s.origem_assinatura || '');
    acompanharLogoDaSessao(s);
    // O id acabou de chegar (ou mudou de e-mail para id): os recibos deste
    // motorista, inclusive os de antes desta versao, passam a levar o dono.
    // Banco local com defeito nao pode derrubar o resto da sessao.
    try { await marcarDonoDosRecibos(); } catch { /* fica para a proxima */ }
    try { await marcarDonoDosLancamentos(); } catch { /* fica para a proxima */ }
    if (s.moeda) {
      Guardado.set('moeda', s.moeda);
      Guardado.set('moeda_simbolo', s.moeda_simbolo || 'R$');
      Guardado.set('moeda_casas', Number.isInteger(s.moeda_casas) ? s.moeda_casas : 2);
      Guardado.set('pais', s.pais || 'BR');
      Guardado.set('ddi', s.ddi || '');
      aplicarMoedaNaTela();
    }
    atualizarCabecalho();
    atualizarVitrines();   // plano e contagem do mes chegaram agora
    await reabrirRecusadosPorCota(s);
    await reabrirRecusadosSemNome(s);
    return s;
  } catch { return null; }
}

// `daCorrida` e a corrida encerrada que vira recibo: origem, destino, data e
// hora de saida ja entram preenchidos.
async function irParaEmitir({ comHoraDeAgora = true, daCorrida = null } = {}) {
  if (daCorrida) {
    preencherComCorrida(daCorrida);
  } else {
    // Recibo avulso depois de um da corrida que nao foi emitido: tira o que
    // veio da corrida, senao o recibo novo sairia com a origem e o destino dela.
    if (reciboDaCorrida) limparCorridaDoFormulario();
    if (comHoraDeAgora) preencherDataEHora();
  }
  // A tela abre primeiro. A lista de locais e o aviso da fila leem o banco do
  // aparelho, que pode falhar ou demorar (ver abrirBanco): antes, eram
  // esperados ANTES de trocar de tela, e com o banco fora do ar o "Gerar
  // recibo" do fim da corrida simplesmente nao reagia, sem mensagem nenhuma.
  mostrar('tela-emitir');
  try { await atualizarSugestoesDeLocal(); } catch (e) { anotarErro('sugestoes', e); }   // aprende o local que acabou de ser usado
  try { await atualizarAvisoFila(); } catch (e) { anotarErro('aviso-fila', e); }
  // O banco nao respondeu: melhor recuperar agora do que na hora de guardar o recibo.
  if (bancoFalhando) recuperarBanco();
}

// O valor e o que ele digitou no "Quanto cobrou?" do fim da corrida, ou
// vazio: o recibo diz o que o passageiro pagou, e na cidade grande quem diz
// isso e o taximetro. A estimativa aparece embaixo do campo, para conferir —
// nunca dentro dele.
let reciboDaCorrida = false;

function preencherComCorrida(c) {
  const saida = agoraLocal(new Date(c.inicio));
  $('data').value = saida.data;
  $('hora').value = saida.hora;
  // A chegada vem da propria corrida: a hora em que encerrou. O km fica em
  // branco para o motorista digitar: a distancia da rota estimada e dado do
  // Google Maps (os termos dele nao deixam esse dado ir para o recibo nem
  // ficar guardado) e nao e o km rodado. Ela aparece so como dica, com o
  // credito "Google Maps", como a estimativa do valor.
  $('hora-fim').value = c.fim ? agoraLocal(new Date(c.fim)).hora : '';
  // Com o caminho gravado (flag do trajeto), o km e o que o GPS do aparelho
  // mediu: dado nosso, pode ir ao recibo. O motorista confere.
  const kmMedido = kmMedidoDaCorrida(c);
  $('km').value = kmMedido;
  const kmDaRota = c.estimativa && typeof c.estimativa.km === 'number' ? kmBR(c.estimativa.km) : '';
  desenharDicaDoKm(kmMedido ? '' : kmDaRota, { medido: !!kmMedido });
  $('origem').value = c.origem || '';
  // Onde a corrida terminou de verdade (o que esta no campo "Chegada" do fim).
  $('destino').value = destinoDoRecibo(c);
  $('valor').value = c.valor_cobrado || '';
  if (FORMAS_DE_PAGAMENTO.includes(c.forma)) $('forma').value = c.forma;
  // O exemplo "45,00" do campo, logo acima da faixa, pareceria um valor sugerido.
  $('valor').placeholder = '0,00';
  const faixa = faixaDaCorrida(c);
  $('dica-estimativa').textContent = faixa
    ? `Estimativa desta corrida: ${textoDaFaixa(faixa)}. Digite o valor cobrado.` : '';
  $('dica-estimativa').hidden = !faixa;
  $('titulo-emitir').textContent = 'Recibo da corrida';
  reciboDaCorrida = true;
}

// "Pela rota do Google Maps: 14,2 km. Digite o km rodado." O nome do Google
// vai num elemento proprio, sem traducao (exigencia de credito dele).
function desenharDicaDoKm(km, { medido = false } = {}) {
  const dica = $('dica-km');
  dica.textContent = medido ? 'Km medido pelo GPS do celular (aproximado). Confira antes de gerar.' : '';
  dica.hidden = !km && !medido;
  if (!km) return;
  const marca = document.createElement('span');
  marca.setAttribute('translate', 'no');
  marca.textContent = 'Google Maps';
  dica.append('Pela rota do ', marca, `: ${km} km. Digite o km rodado.`);
}

function limparCorridaDoFormulario() {
  ['origem', 'destino', 'valor', 'hora-fim', 'km'].forEach((id) => { $(id).value = ''; });
  desenharDicaDoKm('');
  $('forma').selectedIndex = 0;   // a forma tambem pode ter vindo do fim da corrida
  $('valor').placeholder = '45,00';
  $('dica-estimativa').hidden = true;
  $('titulo-emitir').textContent = 'Novo recibo';
  reciboDaCorrida = false;
}
// Sem passar o ouvinte direto: ele receberia o evento do clique como opcoes.
$('btn-novo').addEventListener('click', () => irParaEmitir());
$('btn-voltar').addEventListener('click', voltarParaBase);

// ── Botão voltar do Android ────────────────────────────────────────────────
// No Android o voltar é do sistema, não da tela. Sem ninguém escutando, o
// Capacitor só tenta andar para trás no histórico do WebView — e este app é
// uma página só, sem histórico nenhum. O resultado é o pior possível: o
// motorista aperta voltar e não acontece NADA, como se o aparelho tivesse
// travado. No iPhone o problema não existe porque lá não há esse botão.
//
// Aqui o voltar faz o que faz em qualquer app: fecha o que está por cima,
// senão sobe um nível, e só deixa sair quando já está na tela inicial.
function voltarUmNivel() {
  if (!$('menu-perfil').hidden) { fecharMenu(); return true; }

  if (!$('tela-recibo').hidden) {
    // Veio do histórico volta para o histórico; recém-emitido volta para o
    // formulário; aberto pelo lançamento do caixa volta para o caixa. É o
    // mesmo destino do botão que está na tela.
    if (!$('btn-voltar-caixa').hidden) abrirCaixa(diaDoCaixa);
    else if ($('btn-voltar-historico').hidden) irParaEmitir({ comHoraDeAgora: false });
    else mostrarHistorico();
    return true;
  }

  // A assinatura volta para onde veio, como o "Agora não" (o recibo, se foi
  // aberta por cima dele).
  if (!$('tela-assinatura').hidden) { sairDaAssinatura(); return true; }
  // A vitrine em tela cheia: o voltar e o "Agora não".
  if (!$('tela-vitrine').hidden) { fecharVitrineCheia(); return true; }

  // Caixa: o lançamento volta para onde abriu (o Caixa ou o início), o mês
  // volta para o dia que estava aberto, e o Caixa, para o início. O campo da
  // meta aberto fecha antes, como um menu.
  if (!$('tela-lancamento').hidden) { voltarParaBase(); return true; }
  if (!$('tela-caixa-mes').hidden) { abrirCaixa(diaDoCaixa); return true; }
  if (!$('tela-caixa').hidden) {
    if (!$('form-meta').hidden) { fecharFormularioDaMeta(); desenharCaixa(); }
    else irParaInicio();
    return true;
  }

  if (!$('tela-historico').hidden || !$('tela-perfil').hidden
      || !$('tela-excluir').hidden || !$('tela-tarifa').hidden || !$('tela-indicar').hidden) {
    voltarParaBase();
    return true;
  }

  // O formulário e a corrida deixaram de ser a raiz: a raiz agora é o início.
  // A corrida aberta não se perde — o início mostra o aviso para continuar.
  if (!$('tela-emitir').hidden || !$('tela-corrida').hidden) {
    irParaInicio();
    return true;
  }

  if (!$('tela-cadastro').hidden) { mostrar('tela-login'); return true; }
  if (!$('tela-recuperar').hidden) { mostrar('tela-login'); return true; }

  return false;  // já está na raiz: sair do app é a resposta certa
}

if (P().App) {
  P().App.addListener('backButton', () => {
    if (!voltarUmNivel()) P().App.exitApp();
  });
}

// ── Meus dados ─────────────────────────────────────────────────────────────
//
// Os dados que saem no recibo, editados no proprio app: antes so o site
// tinha essa tela, e quem se cadastrou pelo app nao tinha como corrigir a
// placa nem pôr a cooperativa. Salvar pede a senha, como no site. E-mail,
// CPF, pais e moeda continuam so no site (ver tela-perfil no index.html).
// [id do campo, chave no retrato do motorista, nome no POST /api/perfil]
const CAMPOS_DO_PERFIL = [
  ['p-nome', 'full_name', 'nome_completo'],
  ['p-whats', 'whatsapp', 'whatsapp'],
  ['p-cidade', 'city', 'cidade'],
  ['p-placa', 'plate', 'placa'],
  ['p-modelo', 'vehicle_model', 'modelo_veiculo'],
  ['p-prefixo', 'taxi_prefix', 'prefixo_taxi'],
  ['p-alvara', 'license_number', 'numero_alvara'],
  ['p-cooperativa', 'coop_name', 'cooperativa'],
  ['p-cnpj-cooperativa', 'coop_cnpj', 'cnpj_cooperativa'],
];

const MENSAGENS_DO_PERFIL = {
  senha_incorreta: 'Senha incorreta. Nada foi alterado.',
  muitas_tentativas: 'Muitas tentativas com a senha errada hoje. Tente amanhã ou redefina a senha em "Esqueci minha senha", na tela de entrada.',
  campos_obrigatorios: 'Preencha nome, WhatsApp, cidade e placa.',
  cooperativa_incompleta: 'Cooperativa: preencha o nome e o CNPJ, ou deixe os dois em branco.',
  cnpj_invalido: 'Confira o CNPJ da cooperativa: os dígitos não conferem.',
};

// Campos que o motorista mexeu nesta abertura da tela. A sessao que chega
// depois atualiza so os outros: era tudo ou nada, e uma tecla (ate na senha)
// fazia o Salvar mandar o retrato velho do aparelho por cima do que ele
// tinha mudado no site.
const camposTocados = new Set();
let salvandoPerfil = false;

function preencherPerfil(m, { soNaoTocados = false } = {}) {
  CAMPOS_DO_PERFIL.forEach(([id, chave]) => {
    if (!soNaoTocados || !camposTocados.has(id)) $(id).value = (m && m[chave]) || '';
  });
  $('perfil-email').textContent = m && m.email ? `E-mail da conta: ${m.email}` : '';
}

// Durante o Salvar os campos ficam so de leitura: o que vai e o que estava na
// tela no toque, e uma correcao feita no meio seria apagada no sucesso.
function travarCamposDoPerfil(travar) {
  CAMPOS_DO_PERFIL.forEach(([id]) => { $(id).readOnly = travar; });
  $('p-senha').readOnly = travar;
}

// Cada Salvar e cada abertura da tela ganham um numero: o aviso atrasado de um
// Salvar antigo (a fila que terminou depois dos 8 s) nao escreve por cima.
let ultimoSalvar = 0;

// "Sair" e o login de outro motorista: a tela nao guarda nada de quem saiu
// (os campos ficam no DOM, escondidos) e nao fica travada por um salvamento
// que era da sessao anterior.
function limparPerfil() {
  limparBlocoDoLogo();
  camposTocados.clear();
  salvandoPerfil = false;
  CAMPOS_DO_PERFIL.forEach(([id]) => { $(id).value = ''; });
  $('p-senha').value = '';
  $('perfil-email').textContent = '';
  $('btn-salvar-perfil').disabled = false;
  travarCamposDoPerfil(false);
  ultimoSalvar++;
  avisoPerfil('');
}

function avisoPerfil(texto, ehErro = false) {
  const aviso = $('aviso-perfil');
  aviso.textContent = texto;
  aviso.classList.toggle('erro', ehErro);
  aviso.hidden = !texto;
}

// ── Bloco "Seu logo no recibo" (Meus dados) ────────────────────────────────
// O estado e o do servidor (estadoDoLogo); aqui so se desenha e se pede.
// `logoEscolhido` e a imagem que o motorista acabou de escolher e ainda nao
// enviou: { dataUrl (o que sobe), previa (pequena, para guardar) }.
let logoEscolhido = null;
let enviandoLogo = false;
let remocaoArmada = null;            // o "toque de novo" do Remover

const LOGO_LADO_MAX = 1320;          // o dobro da caixa do servidor (660 x 192)
const LOGO_BYTES_MAX = 1500000;      // o servidor aceita 2 MB; sobra para o JSON

function avisoLogo(texto, ehErro = false) {
  const aviso = $('aviso-logo');
  aviso.textContent = texto;
  aviso.classList.toggle('erro', ehErro);
  aviso.hidden = !texto;
}

// Reduz a imagem escolhida antes de subir: foto de celular tem 4 MB ou mais,
// e o recibo usa uma caixa de 660 x 192. PNG continua PNG (o fundo
// transparente e o melhor para o papel creme); o resto vira JPEG sobre branco.
// Recusa aqui, com a mesma frase do servidor, o que ele recusaria la.
async function reduzirLogo(arquivo) {
  const recusa = (mensagem) => Object.assign(new Error(mensagem), { mensagem });
  const formato = /png/i.test(arquivo.type || '') ? 'image/png' : 'image/jpeg';
  const endereco = URL.createObjectURL(arquivo);
  try {
    const img = new Image();
    img.src = endereco;
    try { await img.decode(); } catch { throw recusa('Não consegui ler o arquivo. Escolha o logotipo em PNG ou JPG.'); }
    const larg = img.naturalWidth, alt = img.naturalHeight;
    if (!larg || !alt) throw recusa('Não consegui ler o arquivo. Escolha o logotipo em PNG ou JPG.');
    if (larg / alt > 6) {
      throw recusa('O logotipo é comprido demais para o recibo. Use uma imagem menos larga, com no máximo 6 vezes a altura.');
    }
    if (alt / larg > 3) {
      throw recusa('O logotipo é alto demais para o recibo. Use uma imagem menos alta, com no máximo 3 vezes a largura.');
    }
    if (Math.max(larg, alt) < 120) {
      throw recusa('A imagem é pequena demais e sairia borrada. Escolha uma com pelo menos 120 pixels.');
    }
    const desenhar = (lado, qualidade) => {
      const fator = Math.min(1, lado / Math.max(larg, alt));
      const tela = document.createElement('canvas');
      tela.width = Math.max(1, Math.round(larg * fator));
      tela.height = Math.max(1, Math.round(alt * fator));
      const ctx = tela.getContext('2d');
      if (formato === 'image/jpeg') { ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, tela.width, tela.height); }
      ctx.drawImage(img, 0, 0, tela.width, tela.height);
      return tela.toDataURL(formato, qualidade);
    };
    const bytesDe = (dataUrl) => Math.floor((dataUrl.length - dataUrl.indexOf(',') - 1) * 3 / 4);
    let dataUrl = '';
    for (const lado of [LOGO_LADO_MAX, 1000, 760, 520]) {
      dataUrl = desenhar(lado, 0.9);
      if (bytesDe(dataUrl) <= LOGO_BYTES_MAX) break;
    }
    if (bytesDe(dataUrl) > LOGO_BYTES_MAX) throw recusa('A imagem é grande demais. Escolha outra, mais simples.');
    return { dataUrl, previa: desenhar(440, 0.85) };
  } finally {
    URL.revokeObjectURL(endereco);
  }
}

function desenharLogo() {
  const bloco = $('logo-bloco');
  const e = estadoDoLogo();
  // Servidor sem o logo, ou estado que ainda nao chegou: o bloco nao aparece.
  if (!e || !e.disponivel) { bloco.hidden = true; return; }
  bloco.hidden = false;
  const pro = !!e.pode_enviar;
  const atual = e.atual, pendente = e.pendente;
  const recusado = e.recusado && !pendente ? e.recusado : null;

  $('logo-selo').textContent = pro ? 'Pro' : 'Só no Pro';
  $('logo-selo').classList.toggle('logo-selo-travado', !pro);

  // Previa: a imagem escolhida agora; senao a que este aparelho mandou para
  // analise; senao o logo aprovado; senao o lugar vazio.
  const guardada = Guardado.get('logo_previa');
  const naMemoria = atual ? logosNaMemoria.get(String(atual.id)) : null;
  const previa = logoEscolhido ? logoEscolhido.dataUrl
    : (pendente && guardada && String(guardada.id) === String(pendente.id) && guardada.dataUrl)
    || (naMemoria ? `data:image/jpeg;base64,${naMemoria.base64}` : '');
  $('logo-previa-img').hidden = !previa;
  $('logo-previa-vazia').hidden = !!previa;
  if (previa) $('logo-previa-img').src = previa; else $('logo-previa-img').removeAttribute('src');
  $('logo-previa-vazia').textContent = pendente && !previa ? 'Logo em análise' : 'Seu logo aqui';

  // Estado, na ordem do que mais importa para ele agora.
  let chip = '', texto = '', ok = false;
  if (logoEscolhido) {
    // escolheu e ainda nao enviou: sem estado, so os botoes
  } else if (pendente) {
    chip = 'Em análise';
    texto = 'Conferimos cada logo antes de ele aparecer nos recibos. Costuma levar 1 dia útil, e a gente avisa por e-mail. '
      + (atual ? 'Até lá, os recibos saem com o seu logo atual.' : 'Até lá, os recibos saem com a marca do Recibo Táxi.');
  } else if (atual && e.sai_nos_recibos) {
    chip = 'No ar'; ok = true;
    texto = 'Sai nos recibos novos. Os já emitidos continuam como saíram.';
  } else if (atual) {
    chip = 'Guardado';
    texto = 'O seu logo está guardado. Ele volta a sair nos recibos quando você assinar o Pro.';
  }
  $('logo-estado').hidden = !chip;
  $('logo-chip').textContent = chip;
  $('logo-chip').classList.toggle('logo-chip-ok', ok);
  $('logo-estado-texto').textContent = texto;

  $('logo-recusa').hidden = !recusado || !!logoEscolhido;
  $('logo-recusa').textContent = recusado
    ? `Seu último envio não foi aprovado: ${recusado.motivo || 'a imagem não pôde ser usada.'} Você pode enviar outro.` : '';

  // No Gratis o bloco explica e leva a assinatura do app; a escolha de
  // arquivo vira uma previa que nao sai do aparelho.
  $('logo-texto').hidden = pro || !!atual;
  $('logo-texto').textContent = pro ? '' : 'No Pro, o seu logotipo sai no lugar do nosso, na página do recibo e no PDF.';
  $('btn-logo-escolher').textContent = !pro ? 'Ver como fica com o meu logo'
    : (logoEscolhido ? 'Escolher outra imagem' : (atual || pendente ? 'Trocar imagem' : 'Escolher imagem'));
  $('logo-aceite-linha').hidden = !(pro && logoEscolhido);
  $('btn-logo-enviar').hidden = !(pro && logoEscolhido);
  $('btn-logo-assinar').hidden = pro;
  $('logo-ajuda').textContent = pro
    ? 'PNG ou JPG, de preferência na horizontal. Sai colorido na página do recibo e no PDF.'
    : (logoEscolhido ? 'A prévia fica só neste aparelho. O logo passa a sair nos recibos depois que você assina.' : '');
  $('logo-ajuda').hidden = !$('logo-ajuda').textContent;

  const podeRemover = !logoEscolhido && !!(atual || pendente);
  $('logo-remover-area').hidden = !podeRemover;
  $('logo-dos-emitidos-linha').hidden = !atual;
  if (!remocaoArmada) $('btn-logo-remover').textContent = atual ? 'Remover logo' : 'Cancelar envio';
}

function desarmarRemocaoDoLogo() {
  if (remocaoArmada) { clearTimeout(remocaoArmada); remocaoArmada = null; }
}

// "Sair" e o login de outro motorista: nada do logo de quem saiu fica na tela.
function limparBlocoDoLogo() {
  logoEscolhido = null; enviandoLogo = false;
  desarmarRemocaoDoLogo();
  $('logo-bloco').hidden = true;
  $('logo-previa-img').removeAttribute('src');
  $('logo-arquivo').value = '';
  $('logo-aceite').checked = false; $('logo-dos-emitidos').checked = false;
  $('btn-logo-enviar').disabled = false; $('btn-logo-remover').disabled = false;
  avisoLogo('');
}

// O botao e um <label> do campo de arquivo: o proprio toque abre o seletor do
// sistema. Aqui so se limpa a escolha anterior (escolher o mesmo arquivo de
// novo tambem tem de avisar) e se atende o teclado.
$('btn-logo-escolher').addEventListener('click', () => {
  vibrar('LIGHT');
  $('logo-arquivo').value = '';
});
$('btn-logo-escolher').addEventListener('keydown', (ev) => {
  if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); $('logo-arquivo').value = ''; $('logo-arquivo').click(); }
});

$('logo-arquivo').addEventListener('change', async () => {
  const arquivo = $('logo-arquivo').files && $('logo-arquivo').files[0];
  if (!arquivo) return;
  avisoLogo('');
  desarmarRemocaoDoLogo();
  try {
    logoEscolhido = await reduzirLogo(arquivo);
  } catch (e) {
    logoEscolhido = null;
    avisoLogo((e && e.mensagem) || 'Não consegui ler o arquivo. Escolha o logotipo em PNG ou JPG.', true);
  }
  $('logo-aceite').checked = false;
  desenharLogo();
});

$('btn-logo-assinar').addEventListener('click', () => {
  vibrar('LIGHT');
  abrirAssinatura('O logo no recibo é do plano Pro.');
});

$('btn-logo-enviar').addEventListener('click', async () => {
  if (enviandoLogo || !logoEscolhido) return;
  if (!$('logo-aceite').checked) {
    avisoLogo('Marque a caixa acima: é preciso confirmar que você pode usar esta marca.', true);
    return;
  }
  enviandoLogo = true;
  const geracao = geracaoDaSessao;
  const daMesmaSessao = () => geracao === geracaoDaSessao;
  $('btn-logo-enviar').disabled = true;
  try {
    if (!(await temRede())) {
      avisoLogo('Enviar o logo precisa de internet. O resto do app funciona sem sinal.', true);
      return;
    }
    avisoLogo('Enviando…');
    // Quem acabou de assinar na loja: o servidor pode ainda nao saber. Rele a
    // sessao antes, para o envio nao voltar com "so no Pro".
    if (!assinaPeloServidor()) await atualizarSessao();
    if (!daMesmaSessao()) return;
    const resp = await api('/api/logo', {
      method: 'POST',
      body: JSON.stringify({ imagem_base64: logoEscolhido.dataUrl, aceite: true }),
    });
    if (!daMesmaSessao()) return;
    const corpo = await resp.json().catch(() => ({}));
    if (resp.status === 201) {
      if (corpo.pendente && corpo.pendente.id) {
        Guardado.set('logo_previa', { id: String(corpo.pendente.id), dataUrl: logoEscolhido.previa });
      }
      logoEscolhido = null;
      $('logo-aceite').checked = false;
      await receberEstadoDoLogo(corpo);
      if (!daMesmaSessao()) return;
      desenharLogo();
      vibrar('HEAVY');
      avisoLogo(corpo.mensagem || 'Logo recebido.');
      return;
    }
    // O api() ja tentou renovar a sessao: 401 aqui e sessao morta de verdade.
    if (resp.status === 401) { encerrarSessao(); return; }
    const porStatus = {
      402: 'O logo no recibo é do plano Pro.'
        + (proPelaLoja ? ' Sua assinatura ainda está sendo confirmada: tente de novo em instantes.' : ''),
      413: 'A imagem é grande demais. Escolha outra, mais simples.',
      503: 'O logo no recibo ainda não está disponível. Tente de novo mais tarde.',
    };
    avisoLogo((resp.status !== 402 && corpo.mensagem) || porStatus[resp.status]
      || 'Não foi possível enviar agora. Tente de novo.', true);
    if (resp.status === 402) { await buscarLogo(); if (daMesmaSessao()) desenharLogo(); }
  } catch {
    if (daMesmaSessao()) avisoLogo('Sem conexão. Enviar o logo precisa de internet.', true);
  } finally {
    if (daMesmaSessao()) { enviandoLogo = false; $('btn-logo-enviar').disabled = false; }
  }
});

// Remover apaga para valer: o primeiro toque arma, o segundo (em ate 4 s) faz.
$('btn-logo-remover').addEventListener('click', async () => {
  const e = estadoDoLogo() || {};
  const rotulo = e.atual ? 'Remover logo' : 'Cancelar envio';
  if (!remocaoArmada) {
    $('btn-logo-remover').textContent = `Toque de novo para ${e.atual ? 'remover' : 'cancelar'}`;
    remocaoArmada = setTimeout(() => { remocaoArmada = null; $('btn-logo-remover').textContent = rotulo; }, 4000);
    return;
  }
  desarmarRemocaoDoLogo();
  $('btn-logo-remover').textContent = rotulo;
  const geracao = geracaoDaSessao;
  const daMesmaSessao = () => geracao === geracaoDaSessao;
  const tambemDosEmitidos = !!e.atual && $('logo-dos-emitidos').checked;
  const idAtual = e.atual ? String(e.atual.id) : '';
  $('btn-logo-remover').disabled = true;
  try {
    if (!(await temRede())) {
      avisoLogo('Remover o logo precisa de internet.', true);
      return;
    }
    avisoLogo('Removendo…');
    const resp = await api('/api/logo/remover', {
      method: 'POST', body: JSON.stringify({ tambem_dos_emitidos: tambemDosEmitidos }),
    });
    if (!daMesmaSessao()) return;
    const corpo = await resp.json().catch(() => ({}));
    if (resp.status === 401) { encerrarSessao(); return; }
    if (!resp.ok) {
      avisoLogo(corpo.mensagem || 'Não foi possível remover agora. Tente de novo.', true);
      return;
    }
    await receberEstadoDoLogo(corpo);
    const feito = corpo.removido || {};
    // Tirado tambem dos emitidos: a imagem sai do aparelho, e o PDF dos
    // recibos antigos volta a marca do Recibo Taxi, como a pagina online.
    if (tambemDosEmitidos && idAtual) {
      try { await apagarLogos([idAtual]); } catch { /* fica para a proxima limpeza */ }
    }
    if (!daMesmaSessao()) return;
    $('logo-dos-emitidos').checked = false;
    desenharLogo();
    avisoLogo(tambemDosEmitidos && feito.retirados
      ? 'Logo removido. Os recibos já emitidos também voltaram à marca do Recibo Táxi.'
      : feito.dos_novos ? 'Logo removido dos próximos recibos. Os já emitidos continuam como saíram.'
        : feito.cancelados ? 'Envio cancelado. O logo que estava em análise foi apagado.'
          : 'Logo removido.');
  } catch {
    if (daMesmaSessao()) avisoLogo('Sem conexão. Remover o logo precisa de internet.', true);
  } finally {
    if (daMesmaSessao()) $('btn-logo-remover').disabled = false;
  }
});

async function abrirPerfil() {
  // Salvamento em curso: so mostra a tela como esta. Zerar a senha e os
  // campos aqui mudava o que o Salvar ia mandar.
  if (salvandoPerfil) { mostrar('tela-perfil'); return; }
  ultimoSalvar++;
  $('p-senha').value = '';
  avisoPerfil('');
  camposTocados.clear();
  preencherPerfil(Guardado.get('motorista') || {});
  // O bloco do logo abre com o que o aparelho ja sabe (funciona sem sinal) e
  // se corrige quando o servidor responder.
  if (!enviandoLogo) { logoEscolhido = null; avisoLogo(''); }
  desarmarRemocaoDoLogo();
  const idDoLogo = ((estadoDoLogo() || {}).atual || {}).id;
  if (idDoLogo) { try { await lerLogo(String(idDoLogo)); } catch { /* sem a previa */ } }
  desenharLogo();
  mostrar('tela-perfil');
  // Os dados de agora (podem ter mudado no site). Chegam depois de a tela
  // abrir; sem sinal, fica o que estava guardado, e o Salvar busca de novo.
  const s = await atualizarSessao();
  if ($('tela-perfil').hidden) return;
  if (s) preencherPerfil(Guardado.get('motorista') || {}, { soNaoTocados: true });
  // O estado do logo de agora (a analise pode ter terminado). Se ele ja
  // escolheu uma imagem enquanto a resposta vinha, a escolha fica.
  buscarLogo().then((novo) => { if (novo && !$('tela-perfil').hidden) desenharLogo(); });
  if (!(Guardado.get('motorista') || {}).full_name) {
    avisoPerfil('Conecte à internet uma vez para o app buscar os seus dados.', true);
  }
}

$('btn-meus-dados').addEventListener('click', () => { vibrar('LIGHT'); abrirPerfil(); });
$('btn-fechar-perfil').addEventListener('click', voltarParaBase);
// A senha nao conta: digitar so a senha nao e mudar os dados.
$('form-perfil').addEventListener('input', (ev) => {
  if (ev.target && ev.target.id && ev.target.id !== 'p-senha') camposTocados.add(ev.target.id);
});

$('form-perfil').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  // A trava liga ANTES do primeiro await: o segundo toque chegava enquanto o
  // app conferia a rede e mandava o pedido duas vezes.
  if (salvandoPerfil) return;
  salvandoPerfil = true;
  // O salvamento e desta sessao: se ele sair (ou outro motorista entrar)
  // enquanto o pedido viaja, nada do que voltar escreve na tela seguinte.
  const geracao = geracaoDaSessao;
  const daMesmaSessao = () => geracao === geracaoDaSessao;
  const botao = $('btn-salvar-perfil');
  botao.disabled = true;
  // O que vale e o que estava na tela NO TOQUE: os campos que ele mexeu e a
  // senha. Os outros saem dos dados de agora do servidor, buscados abaixo.
  const digitados = new Map(CAMPOS_DO_PERFIL
    .filter(([id]) => camposTocados.has(id)).map(([id]) => [id, $(id).value]));
  const senha = $('p-senha').value;
  travarCamposDoPerfil(true);
  const esteSalvar = ++ultimoSalvar;
  // Recibos da fila que ficaram sem cota na passada abaixo: nao somem calados.
  // Contador vivo (a passada pode continuar depois dos 8 s).
  const cont = { semCota: 0 };
  const comAvisoDaCota = (texto) => (cont.semCota
    ? `${texto} Atenção: ${cont.semCota} recibo(s) da fila ficaram sem link e sem QR, porque acabou o limite do mês do plano Grátis.`
    : texto);
  // Como refazer o aviso deste Salvar quando a passada da fila terminar depois.
  let refazerAviso = null;
  try {
    // A mesma regra do servidor, antes de gastar uma tentativa de senha.
    if (!$('p-cooperativa').value.trim() !== !$('p-cnpj-cooperativa').value.trim()) {
      avisoPerfil(MENSAGENS_DO_PERFIL.cooperativa_incompleta, true);
      return;
    }
    if (!(await temRede())) {
      avisoPerfil('Salvar precisa de internet. O resto do app funciona sem sinal.', true);
      return;
    }
    avisoPerfil('Salvando…');
    // Sempre os dados de agora: ele pode ter mudado algo no site depois de
    // abrir a tela, e o Salvar manda os nove campos. Sem conferir, nao salva.
    const sessao = await atualizarSessao();
    if (!daMesmaSessao()) return;
    if (!sessao) {
      avisoPerfil('Não deu para conferir os seus dados agora. Tente de novo em instantes.', true);
      return;
    }
    // A tela mostra o que vai: os campos que ele nao mexeu com os dados de agora.
    preencherPerfil(Guardado.get('motorista') || {}, { soNaoTocados: true });
    // Os recibos da fila sobem antes, com os dados de quando foram emitidos
    // (o servidor grava no recibo o retrato da hora em que ele chega). Espera
    // no maximo 8 s: com fila grande e sinal fraco, o Salvar nao fica preso;
    // o que nao subir a tempo sobe depois, com os dados novos.
    const passada = sincronizar({ semTelaDoPro: true, contador: cont });
    // Passada que termina depois do aviso: o aviso e refeito com os numeros
    // finais (um recibo "ainda na fila" pode ter levado 402 no fim).
    passada.then(() => {
      if (refazerAviso && esteSalvar === ultimoSalvar && daMesmaSessao() && !$('tela-perfil').hidden) refazerAviso();
    });
    await Promise.race([passada, new Promise((ok) => setTimeout(ok, 8000))]);
    if (!daMesmaSessao()) return;
    const atual = Guardado.get('motorista') || {};
    const corpo = Object.fromEntries(CAMPOS_DO_PERFIL.map(([id, chave, campo]) =>
      [campo, String(digitados.has(id) ? digitados.get(id) : (atual[chave] || '')).trim()]));
    corpo.placa = corpo.placa.toUpperCase();
    corpo.senha_atual = senha;
    const resp = await api('/api/perfil', { method: 'POST', body: JSON.stringify(corpo) });
    const r = await resp.json().catch(() => ({}));
    if (!daMesmaSessao()) return;
    if (resp.ok && r.motorista) {
      // Os proximos recibos, inclusive os emitidos sem sinal, ja saem com os
      // dados novos: o recibo copia o retrato guardado na hora em que nasce.
      Guardado.set('motorista', r.motorista);
      atualizarCabecalho();
      atualizarSaudacao();
      $('p-senha').value = '';
      camposTocados.clear();
      preencherPerfil(r.motorista);
      vibrar('HEAVY');
      // Recibo que ainda nao subiu vai ao ar com os dados novos: o que esta
      // na fila e o que espera vaga no plano Gratis (sem link e sem QR).
      refazerAviso = async () => {
        const lista = await listarRecibos();
        const naFila = lista.filter((x) => x.pendente).length;
        const semVaga = lista.filter((x) => x.recusado === 'limite_mensal').length;
        let texto = naFila
          ? `Dados salvos. ${naFila} recibo(s) ainda na fila vão subir com os dados novos.`
          : 'Dados salvos. Os próximos recibos já saem com eles.';
        if (semVaga) {
          texto += ` ${semVaga} recibo(s) estão sem link e sem QR, esperando vaga no plano Grátis;`
            + ' quando subirem, vão com os dados novos.';
        }
        // Vermelho se algum ficou sem cota AGORA, nesta passada: e novidade.
        avisoPerfil(texto, cont.semCota > 0);
      };
      await refazerAviso();
      return;
    }
    // O api() ja tentou renovar a sessao: 401 aqui e sessao morta de verdade.
    if (resp.status === 401) { encerrarSessao(); return; }
    const erroDoSalvar = MENSAGENS_DO_PERFIL[r.erro] || r.mensagem
      || (resp.status >= 500 ? 'O serviço está fora do ar agora. Tente de novo em instantes.'
        : 'Não foi possível salvar agora. Tente de novo.');
    refazerAviso = () => avisoPerfil(comAvisoDaCota(erroDoSalvar), true);
    refazerAviso();
  } catch {
    if (daMesmaSessao()) avisoPerfil(comAvisoDaCota('Sem conexão. Salvar precisa de internet.'), true);
  } finally {
    // So destrava se ainda for a mesma sessao: o limparPerfil() do "Sair" ja
    // destravou, e um salvamento antigo nao pode destravar o da sessao nova.
    if (daMesmaSessao()) {
      salvandoPerfil = false;
      botao.disabled = false;
      travarCamposDoPerfil(false);
    }
  }
});

// As duas lojas exigem que quem cria conta dentro do app consiga apagar dentro
// do app: Apple na 5.1.1(v), Google na politica de exclusao de dados. Mandar
// para o site nao cumpre.
$('btn-excluir-conta').addEventListener('click', () => {
  $('form-excluir').reset();
  $('erro-excluir').hidden = true;
  mostrar('tela-excluir');
});
$('btn-fechar-excluir').addEventListener('click', voltarParaBase);

$('form-excluir').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const erro = $('erro-excluir');
  erro.hidden = true;

  if ($('confirmacao-exclusao').value.trim().toLocaleUpperCase('pt-BR') !== 'EXCLUIR') {
    erro.textContent = 'Digite EXCLUIR, em maiúsculas, para confirmar.';
    erro.hidden = false;
    return;
  }

  // A fila fica no aparelho. Apagar a conta com recibo por subir perderia
  // aquele recibo para sempre, e o passageiro ja foi embora com o link.
  const naFila = (await pendentes()).length;
  if (naFila) {
    erro.textContent = `${naFila} recibo(s) ainda não subiram. Espere o sinal ` +
      'voltar antes de excluir, senão eles se perdem.';
    erro.hidden = false;
    return;
  }

  const botao = ev.target.querySelector('button[type="submit"]');
  botao.disabled = true;
  try {
    const resp = await api('/api/excluir-conta', {
      method: 'POST',
      body: JSON.stringify({ senha: $('senha-exclusao').value }),
    });
    if (resp.ok) {
      await limparRecibosLocais();
      // A conta ja saiu do servidor (com a copia do caixa). O caixa local sai
      // junto, e um defeito no banco local nao prende ninguem na conta apagada.
      try { await limparLancamentosLocais(); } catch { /* fica no aparelho, sem conta */ }
      vibrar('HEAVY');
      encerrarSessao();
      return;
    }
    const corpo = await resp.json().catch(() => ({}));
    erro.textContent = {
      senha_incorreta: 'Senha incorreta. A conta não foi excluída.',
      assinatura_ativa: 'Não conseguimos cancelar sua assinatura agora, então a '
        + 'conta não foi excluída — apagá-la deixaria a cobrança ativa. Tente de novo.',
      assinatura_na_loja: 'Cancele a assinatura nos Ajustes do aparelho primeiro. '
        + 'Só a loja pode parar essa cobrança; apagar a conta aqui não pararia.',
      muitas_tentativas: 'Muitas tentativas com a senha errada hoje. Tente amanhã ou use "Esqueci minha senha" no login.',
    }[corpo.erro] || 'Não foi possível excluir agora. Tente de novo.';
    erro.hidden = false;
  } catch {
    erro.textContent = 'Sem conexão. A exclusão precisa de internet.';
    erro.hidden = false;
  } finally {
    botao.disabled = false;
  }
});
$('btn-sair').addEventListener('click', encerrarSessao);

// Sem nome do passageiro, a rota vira o titulo do item: e o que distingue um
// recibo do outro.
async function mostrarHistorico() {
  const lista = await listarRecibos();
  $('lista-historico').innerHTML = lista.length
    ? lista.map((r) => `
        <div class="item" role="button" data-rid="${r.rid}">
          <div>
            <strong>${r.dados.passageiro || `${r.dados.origem} → ${r.dados.destino}`}</strong>
            <small>${formatarBR(r.dados.data)} · ${r.dados.passageiro
              ? `${r.dados.origem} → ${r.dados.destino}` : 'sem nome do passageiro'}</small>
          </div>
          <div class="item-direita">
            <span class="item-valor">${simboloDe(r.dados)} ${r.dados.valor_exibido}</span>
            <small>${r.pendente ? '⏳ na fila' : r.recusado ? '⚠ ' + motivoRecusa(r.recusado) : '✓ enviado'}</small>
          </div>
          <span class="item-seta" aria-hidden="true">›</span>
        </div>`).join('')
    : '<p class="ajuda">Nenhum recibo ainda.</p>';
  mostrar('tela-historico');
}

$('btn-historico').addEventListener('click', mostrarHistorico);
$('btn-voltar-historico').addEventListener('click', mostrarHistorico);

// Tocar num recibo do historico abre a mesma tela do recibo recem-emitido,
// com WhatsApp e PDF. E o reenvio: passageiro que perdeu a mensagem, ou
// recibo que ficou na fila e o motorista quer conferir.
$('lista-historico').addEventListener('click', async (ev) => {
  const item = ev.target.closest('.item[data-rid]');
  if (!item) return;
  const recibo = (await listarRecibos()).find((r) => r.rid === item.dataset.rid);
  if (!recibo) return;
  vibrar('LIGHT');
  abrirRecibo(recibo, { doHistorico: true });
  // So quem ainda nao subiu precisa esperar; o que ja tem pagina no ar abre
  // pronto para enviar.
  if (recibo.pendente || recibo.recusado) await esperarSubir(recibo.rid);
});

// O sinal voltou com o recibo aberto na tela: redesenha, para o estado e a
// legenda do QR dizerem que ele ja esta no ar. So quando o estado mudou de
// verdade: redesenhar apaga o aviso do e-mail que o motorista pode estar lendo.
async function redesenharReciboAberto() {
  if ($('tela-recibo').hidden) return;
  const rid = $('btn-compartilhar').dataset.rid;
  const atual = (await listarRecibos()).find((r) => r.rid === rid);
  // Confere de novo depois do await: o motorista pode ter aberto outro recibo.
  if (atual && $('btn-compartilhar').dataset.rid === rid
      && estadoDoRecibo(atual) !== $('recibo').dataset.estado) mostrarRecibo(atual);
}

window.addEventListener('online', async () => {
  await sincronizar(); atualizarAvisoFila(); redesenharReciboAberto(); acompanharMapaDoReciboAberto();
});
window.addEventListener('offline', atualizarAvisoFila);

// No aparelho o evento do plugin é mais confiável que o do navegador.
if (P().Network) {
  P().Network.addListener('networkStatusChange', async (st) => {
    if (st.connected) await sincronizar();
    atualizarAvisoFila();
    redesenharReciboAberto();
    if (st.connected) acompanharMapaDoReciboAberto();
  });
}

// Voltar ao app (do WhatsApp, do Waze, de uma ligacao) e um bom momento para
// a fila tentar de novo: o sinal pode ter voltado sem o aparelho avisar, e o
// servidor que estava fora do ar pode ter voltado.
if (P().App) {
  P().App.addListener('resume', async () => {
    if (!token() || !(await pendentes()).length) return;
    await sincronizar();
    atualizarAvisoFila();
    redesenharReciboAberto();
  });
  // O recibo na tela ainda sem o mapa de ruas: pede de novo ao voltar.
  P().App.addListener('resume', () => { acompanharMapaDoReciboAberto(); });
}

// ── Tela inicial ───────────────────────────────────────────────────────────
function primeiroNome(nome) {
  return String(nome || '').trim().split(/\s+/)[0] || '';
}

function atualizarSaudacao() {
  const nome = primeiroNome((Guardado.get('motorista') || {}).full_name);
  $('titulo-inicio').textContent = nome ? `Olá, ${nome}` : 'Olá';
}

const horaDe = (iso) => agoraLocal(new Date(iso)).hora;

function mostrarCorridaAberta() {
  const c = corridaAtual();
  $('btn-continuar-corrida').hidden = !c;
  if (!c) return;
  $('corrida-aberta-rotulo').textContent = c.fim
    ? 'Corrida encerrada · falta o recibo' : 'Corrida em andamento';
  $('corrida-aberta-destino').textContent = c.fim ? destinoDoRecibo(c) : c.destino;
  $('corrida-aberta-desde').textContent = c.fim
    ? `Das ${horaDe(c.inicio)} às ${horaDe(c.fim)} · toque para decidir`
    : `Desde as ${horaDe(c.inicio)} · toque para continuar`;
}

function irParaInicio() {
  atualizarSaudacao();
  mostrarCorridaAberta();
  mostrar('tela-inicio');
  desenharCaixaDoInicio();
  mostrarVitrineDoInicio();
}

$('btn-ir-emitir').addEventListener('click', () => { vibrar('LIGHT'); irParaEmitir(); });
// Uma corrida por vez: com uma aberta, "Fazer corrida" volta para ela.
$('btn-ir-corrida').addEventListener('click', () => { vibrar('LIGHT'); abrirCorrida(); });
$('btn-continuar-corrida').addEventListener('click', () => { vibrar('LIGHT'); abrirCorrida(); });

// ── Caixa: telas ───────────────────────────────────────────────────────────
//
// O cartao do inicio, o dia (tela-caixa, tela de base), o mes (tela-caixa-mes)
// e o lancamento (tela-lancamento). O que e guardado e como sobe esta em
// "Caixa: lançamentos no aparelho"; as contas, no caixa.js. Tudo o que o
// motorista escreveu (rota, observacao, forma) entra por textContent, nunca
// cru no innerHTML: a observacao "<img onerror=...>" viraria codigo rodando.

let diaDoCaixa = '';             // o dia aberto no Caixa ('' = hoje)
let diaDesenhado = '';           // o dia que a tela mostra, ou o que a seta acabou de pedir (ver mudarDiaDoCaixa)
let mesDoCaixa = '';             // o mes aberto na tela do mes
let ultimoDiaDoCaixa = '';       // ate onde as setas vao, da ultima leitura (ver diaFinalDoCaixa)
// Cada desenho ganha um numero e so o ultimo escreve: dois toques rapidos na
// seta leem o banco duas vezes, e a leitura do dia anterior podia chegar
// depois e pintar a tela com o dia errado.
let desenhosDoCaixa = 0;
let desenhosDoMes = 0;
let desenhosDoInicio = 0;
let confirmacaoDoInicio = null;  // { texto, dia, ate }: "Corrida lançada: R$ 58,00" por ~5 s
let apagaConfirmacao = null;

// As mesmas do recibo.
const FORMAS_DE_PAGAMENTO = ['Pix', 'Dinheiro', 'Cartão', 'Aplicativo'];

// O codigo que criarLancamento/editarLancamento recusam, em palavras.
const MENSAGENS_DO_CAIXA = {
  valor_invalido: 'Confira o valor.',
  data_invalida: 'Confira a data: vale de 2000 até hoje.',
  tipo_invalido: 'Escolha receita ou despesa.',
  categoria_invalida: 'Escolha a categoria.',
  campo_longo: 'A observação passou de 120 letras.',
  km_invalido: 'O km desta corrida não serve. Lance sem ele, pelo Caixa.',
  litros_invalido: 'Litros: só o número, ex.: 30,5. Ou deixe em branco.',
  corrida_invalida: 'Esta corrida está sem a hora de saída. Gere o recibo ou lance pelo Caixa.',
  sem_sessao: 'Entre na sua conta para lançar no caixa.',
};

const MOTIVO_DO_CAIXA_NO_PRO = 'O Pro mostra os meses anteriores do seu caixa.';

// A moeda dos totais e a de agora (a do cadastro). As casas sao as do
// caixa.js, a mesma tabela do servidor; o simbolo, o que veio com a sessao.
function moedaDoCaixa() {
  const m = moedaAtual();
  return { codigo: m.codigo, simbolo: m.simbolo, casas: Caixa.casasDaMoeda(m.codigo) };
}

// Os valores do Caixa abrem cobertos (pedido do Anderson, 2026-11-27): o
// motorista abre o app com o passageiro no carro, ou passa o celular a
// alguem, e quanto ele ganhou no dia nao e da conta de ninguem. O olho mostra
// os numeros. Um estado so para o cartao do inicio e as duas telas do Caixa,
// e nao guardado: toda abertura do app comeca coberta, e a ida ao fundo (o
// Waze da corrida, o WhatsApp do recibo, a tela bloqueada) e o Sair cobrem de
// novo (ver aplicarOlho). Os formularios (o lancamento editado, a meta)
// mostram o valor de verdade: editar e ato dele.
let valoresVisiveis = false;
// A mesma para qualquer valor, e nunca tirada do numero: com o tamanho dele,
// "R$ ••••••" diria que o dia passou de mil.
const MASCARA = '••••';

const dinheiro = (centavos, m = moedaDoCaixa()) => Caixa.formatar(centavos, m.casas, m.simbolo);
// Todo valor em dinheiro das telas do Caixa passa por aqui: o numero, ou
// "R$ ••••". Coberto, sem o sinal: o "−" diria que o dia fechou no vermelho.
const valorNaTela = (centavos, m) => (valoresVisiveis ? dinheiro(centavos, m) : `${m.simbolo} ${MASCARA}`);
const exemploDoValor = (casas) => (0).toLocaleString('pt-BR', { minimumFractionDigits: casas, maximumFractionDigits: casas });
const plural = (n, um, varios) => `${n} ${n === 1 ? um : varios}`;
// A cor do liquido. Coberto, nenhuma: o verde ou o coral entregaria o sinal.
const corDoValor = (centavos) => (!valoresVisiveis ? '' : centavos > 0 ? 'valor-receita' : centavos < 0 ? 'valor-despesa' : '');
// "+ R$ 398,40" e "− R$ 86,00" (coberto, "+ R$ ••••"); o zero vai sem sinal.
// O sinal aqui e o do tipo, e nao o do numero, e o zero ja esta no
// "0 lançamentos" ao lado: coberto, nada disso diz quanto foi.
const comSinal = (tipo, centavos, m) => `${centavos ? `${tipo === 'despesa' ? '−' : '+'} ` : ''}${valorNaTela(centavos, m)}`;
const ultimaForma = () => (FORMAS_DE_PAGAMENTO.includes(Guardado.get('caixa_forma')) ? Guardado.get('caixa_forma') : 'Pix');

function nomeDoMesComMaiuscula(mes) {
  const nome = Caixa.nomeDoMes(mes);
  return nome.charAt(0).toUpperCase() + nome.slice(1);
}

// "Outubro" no ano corrente; "Dezembro de 2025" em outro ano.
function nomeCurtoDoMes(mes, mesAtual) {
  const nome = nomeDoMesComMaiuscula(mes);
  return String(mes).slice(0, 4) === String(mesAtual).slice(0, 4) ? nome.replace(/ de \d{4}$/, '') : nome;
}

// "Hoje, qui 26/11", "Ontem, qua 25/11" ou "ter, 24/11".
function tituloDoDia(dia, hoje) {
  const curta = Caixa.dataCurta(dia, hoje);
  if (dia === hoje) return `Hoje, ${curta.replace(', ', ' ')}`;
  if (dia === Caixa.somarDias(hoje, -1)) return `Ontem, ${curta.replace(', ', ' ')}`;
  return curta;
}

// Elemento com texto, sem innerHTML (ver o comeco da secao).
function el(tag, classe, texto) {
  const e = document.createElement(tag);
  if (classe) e.className = classe;
  if (texto != null) e.textContent = texto;
  return e;
}

// Sem replaceChildren: o Android 7 (minSdk 24) pode estar com um WebView
// anterior a ele.
function trocarFilhos(pai, filhos) {
  pai.textContent = '';
  filhos.forEach((f) => pai.appendChild(f));
}

// Total de receitas ou de despesas: com sinal e na cor do tipo; o zero, sem
// sinal e sem cor (um "R$ 0,00" verde parecia dinheiro que entrou).
function desenharTotal(campo, tipo, centavos, m) {
  campo.textContent = comSinal(tipo, centavos, m);
  campo.className = centavos ? (tipo === 'despesa' ? 'valor-despesa' : 'valor-receita') : '';
}

function notaDeOutrasMoedas(nota, n) {
  nota.hidden = !n;
  nota.textContent = n ? `${plural(n, 'lançamento', 'lançamentos')} em outra moeda ${n === 1 ? 'fica' : 'ficam'} fora desta conta.` : '';
}

// ── Olho ───────────────────────────────────────────────────────────────────
// Cada tela guarda a ultima leitura (cartaoDoInicio, caixaNaTela, mesNaTela)
// e se pinta a partir dela numa funcao sem espera (pintarCaixaDoInicio,
// pintarCaixa, pintarMesDoCaixa): o olho redesenha na hora, sem ler o banco.
//
// O desenho do olho e o do Lucide (licenca ISC): aberto com os valores
// cobertos (o toque mostra), riscado com eles a mostra (o toque cobre).
const svgDoOlho = (tracos) => '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
  + `stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${tracos}</svg>`;
const OLHO_ABERTO = svgDoOlho('<path d="M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0"/>'
  + '<circle cx="12" cy="12" r="3"/>');
const OLHO_RISCADO = svgDoOlho('<path d="M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49"/>'
  + '<path d="M14.084 14.158a3 3 0 0 1-4.242-4.242"/>'
  + '<path d="M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143"/>'
  + '<path d="m2 2 20 20"/>');

function desenharOlhos() {
  document.querySelectorAll('.olho').forEach((botao) => {
    botao.innerHTML = valoresVisiveis ? OLHO_RISCADO : OLHO_ABERTO;
    botao.setAttribute('aria-label', valoresVisiveis ? 'Esconder valores' : 'Mostrar valores');
  });
}

// Troca o estado e repinta, na mesma hora, o cartao e as duas telas do
// Caixa, abertos ou nao: o que ficou desenhado numa tela escondida tambem se
// cobre. Nada de esperar o banco aqui: com uma leitura no meio, o numero
// ficaria na tela ate ela terminar, e e nesse meio-tempo que o sistema tira
// a foto do app para a lista de apps abertos.
function aplicarOlho(visiveis) {
  valoresVisiveis = !!visiveis;
  desenharOlhos();
  pintarCaixaDoInicio();
  pintarCaixa();
  pintarMesDoCaixa();
}

const cobrirValores = () => { if (valoresVisiveis) aplicarOlho(false); };

document.querySelectorAll('.olho').forEach((botao) => botao.addEventListener('click', () => {
  vibrar('LIGHT');
  aplicarOlho(!valoresVisiveis);
}));
// Ao ir para o fundo: o 'pause' do Capacitor e, no WebView, a pagina que fica
// escondida. O que chegar primeiro cobre; o outro nao acha nada a cobrir.
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'hidden') cobrirValores(); });
if (P().App) P().App.addListener('pause', cobrirValores);
// No iPhone, os dois chegam tarde: o WebKit congela a tela antes de avisar a
// pagina, e a foto do app para a lista de apps abertos saia com os numeros; o
// seletor de apps, aberto de dentro do app, nem os manda. O que chega antes,
// com a tela ainda desenhando, e o appStateChange com isActive false (o
// willResignActive do sistema): cobre ali. Cobre tambem ao puxar a Central de
// Controle ou a de Notificacoes, numa ligacao e num aviso do sistema (compra,
// localizacao), e ele toca no olho de novo. No Android esse aviso vem depois
// do 'pause', que ja cobriu.
if (P().App) P().App.addListener('appStateChange', ({ isActive } = {}) => { if (!isActive) cobrirValores(); });
desenharOlhos();

// ── Cartao do inicio ───────────────────────────────────────────────────────
let cartaoDoInicio = null;       // { r, m }: o resumo de hoje da ultima leitura

async function desenharCaixaDoInicio() {
  const vez = ++desenhosDoInicio;
  const m = moedaDoCaixa();
  let r;
  try {
    r = Caixa.resumoDoDia(await listarLancamentos(), Caixa.diaLocal(), m.codigo);
  } catch {
    // Banco local com defeito: sem cartao, e o inicio segue de pe. O que ele
    // tinha sai junto, para o olho fechado nao deixar numero escondido ali.
    if (vez === desenhosDoInicio) {
      cartaoDoInicio = null;
      $('caixa-inicio').hidden = true;
      ['caixa-inicio-valor', 'caixa-inicio-linha', 'inicio-meta-texto'].forEach((id) => { $(id).textContent = ''; });
    }
    return;
  }
  if (vez !== desenhosDoInicio) return;
  cartaoDoInicio = { r, m };
  $('caixa-inicio').hidden = false;
  pintarCaixaDoInicio();
  mostrarConfirmacaoDoInicio();
}

function pintarCaixaDoInicio() {
  if (!cartaoDoInicio) return;
  const { r, m } = cartaoDoInicio;
  const vazio = !r.nReceitas && !r.nDespesas;
  const valor = $('caixa-inicio-valor');
  // So lancamentos de outra moeda (os recibos de antes de ele trocar a moeda
  // no site): ficam fora da conta, mas existem, e o Caixa aberto pelo cartao
  // os lista. "Nenhum lançamento hoje" desmentia a tela seguinte.
  valor.textContent = !vazio ? valorNaTela(r.liquido, m)
    : r.outrasMoedas ? `${plural(r.outrasMoedas, 'lançamento', 'lançamentos')} em outra moeda` : 'Nenhum lançamento hoje';
  valor.className = `caixa-cartao-valor ${vazio ? 'vazio' : corDoValor(r.liquido)}`;
  $('caixa-inicio').classList.toggle('vazio', vazio);   // a frase de ponta a ponta (ver o app.css)
  $('caixa-inicio-linha').hidden = vazio;
  $('caixa-inicio-linha').textContent = vazio ? '' : linhaSemQuebra([`Receitas ${valorNaTela(r.receitas, m)}`,
    `Despesas ${valorNaTela(r.despesas, m)}`, ...(r.nCorridas ? [plural(r.nCorridas, 'corrida', 'corridas')] : [])]);
  // A meta do dia, a mesma do Caixa: ele ve de relance quanto falta, e a
  // barra nao diz quanto ele ganhou. Sem meta, o convite.
  const meta = metaDoDia();
  $('caixa-inicio-meta').hidden = !meta;
  $('btn-inicio-definir-meta').hidden = !!meta;
  $('inicio-meta-texto').textContent = '';
  if (meta) {
    const p = Caixa.progressoDaMeta(r.liquido, meta);
    const parte = Math.round(p.fracao * 100);
    $('inicio-meta-preenchida').style.width = `${parte}%`;
    $('inicio-meta-barra').setAttribute('aria-valuenow', String(parte));
    $('inicio-meta-texto').classList.toggle('batida', p.batida);
    $('inicio-meta-texto').textContent = textoDaMeta(p, true, m);
  }
  // Sem nada a cobrir (nenhum lancamento, ou so de outra moeda, e sem meta), sem olho.
  $('btn-olho-inicio').hidden = vazio && !meta;
}

// "Receitas R$ 298,40 · Despesas R$ 110,00 · 4 corridas" nao cabe numa linha
// do cartao, e quebrava no meio de um pedaço ("· 4" / "corridas"). Com espaco
// que nao quebra dentro de cada pedaço e antes do "·", a linha so quebra entre eles.
const linhaSemQuebra = (pedacos) => pedacos.map((p) => p.replace(/ /g, ' ')).join(' · ');

// "Corrida lançada: R$ 58,00" depois do "Só lançar no caixa", por ~5 s: e o
// recibo que ele nao tirou, a prova de que a corrida nao se perdeu.
// Com o cartao no topo do inicio, a linha que some encolhia o cartao e puxava
// "Emitir recibo" e "Fazer corrida" para cima, embaixo do dedo de quem ia
// tocar neles. Some so o texto; o espaco fica ate o proximo desenho do
// cartao (a proxima volta ao inicio), com a altura que o texto tinha: a frase
// longa ("no caixa de ontem", "Outubro fica no Pro") ocupa duas linhas, e o
// espaco de uma so ainda puxava os caminhos 20 px.
function mostrarConfirmacaoDoInicio() {
  const linha = $('caixa-inicio-confirmacao');
  const resta = confirmacaoDoInicio ? confirmacaoDoInicio.ate - Date.now() : 0;
  linha.hidden = resta <= 0;
  linha.style.minHeight = '';   // a altura presa no apagar vale so ate aqui
  if (resta <= 0) { confirmacaoDoInicio = null; return; }
  linha.textContent = confirmacaoDoInicio.texto;
  clearTimeout(apagaConfirmacao);
  apagaConfirmacao = setTimeout(() => {
    confirmacaoDoInicio = null;
    linha.style.minHeight = `${linha.getBoundingClientRect().height}px`;
    linha.textContent = '\u00a0';
  }, resta);
}

// Com a confirmacao da corrida a vista, o toque abre o dia em que ela entrou
// (ontem, na corrida que passou da meia-noite), e nao hoje, onde ela nao esta.
$('btn-abrir-caixa').addEventListener('click', () => {
  vibrar('LIGHT');
  abrirCaixa(confirmacaoDoInicio && confirmacaoDoInicio.ate > Date.now() ? confirmacaoDoInicio.dia : undefined);
});
$('btn-inicio-lancamento').addEventListener('click', () => { vibrar('LIGHT'); abrirLancamento(); });
// "Definir meta do dia" do cartao: o Caixa de hoje com o campo da meta ja
// aberto e o foco no valor, tudo no mesmo toque (no iPhone, o teclado so sobe
// se o focus() vier dele). O desenho do Caixa, que chega depois, deixa o
// campo aberto (ver desenharMeta).
$('btn-inicio-definir-meta').addEventListener('click', () => {
  vibrar('LIGHT');
  abrirCaixa();
  // O campo da meta mora no dia, e o ultimo desenho do Caixa pode te-lo
  // deixado escondido: um dia do mes passado no Gratis, ou o do Pro que saiu
  // (o Sair o redesenha sem o plano). O desenho de hoje so vem depois da
  // leitura do banco, e o focus() num campo escondido nao pega: o teclado nao
  // subia. Hoje nunca fica bloqueado: o dia volta a vista ja aqui, como o
  // desenho dele vai deixar (o do bloqueio ja esvaziou os valores).
  $('caixa-dia').hidden = false; $('btn-abrir-mes').hidden = false; $('caixa-bloqueio').hidden = true;
  abrirFormularioDaMeta();
});
$('btn-caixa').addEventListener('click', () => { vibrar('LIGHT'); abrirCaixa(); });

// ── Caixa do dia ───────────────────────────────────────────────────────────
// Mostra na hora e desenha em seguida: a leitura do banco leva milissegundos,
// e o toque nao espera por ela. Ao abrir, os recibos que o caixa ainda nao
// tem viram receitas (o recibo recusado por cota tambem).
// Hoje fica guardado como '' (o hoje do relogio), e nao com a data: o Caixa
// aberto as 23h59 e deixado na tela (ou no fundo) seguia no dia que passou,
// e o "+ Lançamento" de depois da meia-noite lancava nele, sem hora e calado (no
// Gratis, na virada do mes, o Salvar ainda era recusado).
function abrirCaixa(dia) {
  diaDoCaixa = dia && dia !== Caixa.diaLocal() ? dia : '';
  diaDesenhado = '';
  fecharFormularioDaMeta();
  mostrar('tela-caixa');
  return desenharCaixa().then(async () => {
    try { if (await completarCaixaComRecibos()) await desenharCaixa(); } catch { /* fica para a proxima abertura */ }
  });
}

// O ultimo dia que o Caixa mostra: hoje, ou o do lancamento com data
// adiantada. O formulario vai so ate hoje, mas o recibo nao tem esse limite, e
// o recibo emitido com a data errada para a frente vira receita naquele dia.
// Com as telas presas em hoje, ela ficava fora de todas (o dia, a seta, o mes,
// e a linha dela na lista do mes abria hoje), sem como corrigir nem apagar.
function diaFinalDoCaixa(lista, hoje) {
  let fim = hoje;
  for (const l of lista) if (l && !l.apagado && Caixa.dataReal(l.data) && l.data > fim) fim = l.data;
  return fim;
}

// A ultima leitura do Caixa do dia, que o olho repinta sem ler o banco.
let caixaNaTela = null;          // { lista, hoje, fim, dia, m }

async function desenharCaixa() {
  const vez = ++desenhosDoCaixa;
  const hoje = Caixa.diaLocal();
  let lista = [];
  try { lista = await listarLancamentos(); } catch { /* banco local com defeito: o dia aparece vazio */ }
  if (vez !== desenhosDoCaixa) return;
  // A seta da direita nao leva a um dia que ainda nao chegou (a nao ser o de
  // um lancamento com data adiantada), pelo relogio de cada desenho: o app
  // aberto de um dia para o outro redesenha o dia escolhido como "Ontem".
  const fim = diaFinalDoCaixa(lista, hoje);
  ultimoDiaDoCaixa = fim;
  const dia = diaDoCaixa && diaDoCaixa <= fim ? diaDoCaixa : hoje;
  diaDoCaixa = dia === hoje ? '' : dia;   // hoje segue o relogio (ver abrirCaixa)
  diaDesenhado = dia;
  caixaNaTela = { lista, hoje, fim, dia, m: moedaDoCaixa() };
  pintarCaixa();
}

// Os campos de valor do dia e do bloqueio. A pintura comeca esvaziando
// todos: o dia liberado que fica por tras do bloqueio (e a isca, por tras do
// dia) guardava os numeros de quando o olho estava aberto, escondidos na
// pagina depois de ele fechar.
const VALORES_DO_DIA = ['caixa-liquido', 'caixa-receitas', 'caixa-despesas', 'btn-mudar-meta', 'meta-texto',
  'caixa-mes-liquido', 'caixa-mes-dias'];

function pintarCaixa() {
  if (!caixaNaTela) return;
  const { lista, hoje, fim, dia, m } = caixaNaTela;
  VALORES_DO_DIA.forEach((id) => { $(id).textContent = ''; });
  trocarFilhos($('caixa-lista'), []);
  $('caixa-bloqueio').querySelector('.caixa-bloqueio-isca').textContent = '';
  $('caixa-dia-titulo').textContent = tituloDoDia(dia, hoje);
  $('btn-dia-seguinte').disabled = dia >= fim;
  $('btn-dia-anterior').disabled = dia <= '2000-01-01';
  const mes = Caixa.mesDe(dia);
  const mesAtual = Caixa.mesDe(hoje);
  // No Gratis, o dia de um mes anterior mostra so o total do mes e o convite:
  // nem o liquido do dia, nem os lancamentos, nem o mes saem do bloqueio.
  const liberado = Caixa.mesLiberado(mes, mesAtual, ehPro());
  $('caixa-dia').hidden = !liberado;
  $('btn-abrir-mes').hidden = !liberado;
  $('caixa-bloqueio').hidden = liberado;
  if (!liberado) {
    desenharBloqueio($('caixa-bloqueio'), Caixa.resumoDoMes(lista, mes, m.codigo), mes, mesAtual, m);
    return;
  }

  const r = Caixa.resumoDoDia(lista, dia, m.codigo);
  $('caixa-liquido').textContent = valorNaTela(r.liquido, m);
  $('caixa-liquido').className = `caixa-heroi-valor ${corDoValor(r.liquido)}`;
  $('caixa-liquido-rotulo').textContent = dia === hoje ? 'líquido de hoje'
    : dia === Caixa.somarDias(hoje, -1) ? 'líquido de ontem' : 'líquido do dia';
  desenharMeta(r.liquido, dia === hoje, m);
  desenharTotal($('caixa-receitas'), 'receita', r.receitas, m);
  desenharTotal($('caixa-despesas'), 'despesa', r.despesas, m);
  $('caixa-n-receitas').textContent = plural(r.nReceitas, 'lançamento', 'lançamentos');
  $('caixa-n-despesas').textContent = plural(r.nDespesas, 'lançamento', 'lançamentos');
  notaDeOutrasMoedas($('caixa-outras-moedas'), r.outrasMoedas);

  const doDia = Caixa.doDia(lista, dia);
  trocarFilhos($('caixa-lista'), doDia.map((l) => itemDoCaixa(l, m)));
  $('caixa-vazio').hidden = doDia.length > 0;

  const doMes = Caixa.resumoDoMes(lista, mes, m.codigo);
  $('caixa-mes-nome').textContent = nomeDoMesComMaiuscula(mes);
  $('caixa-mes-liquido').textContent = `Líquido ${valorNaTela(doMes.liquido, m)}`;
  $('caixa-mes-liquido').className = `caixa-mes-liquido ${corDoValor(doMes.liquido)}`;
  $('caixa-mes-dias').textContent = doMes.diasTrabalhados
    ? `${plural(doMes.diasTrabalhados, 'dia trabalhado', 'dias trabalhados')} · ${valorNaTela(doMes.mediaPorDia, m)}/dia`
    : 'Nenhum dia trabalhado ainda';
}

// Uma linha da lista do dia: hora, "Corrida · Pix", embaixo os litros, a rota
// ou a observacao, e o valor com o sinal. A forma igual a categoria nao se
// repete ("Aplicativo · Aplicativo"). O valor vai sem o simbolo (o dia e todo
// na mesma moeda); o de outra moeda, com o dele. Coberto, "+ ••••" na cor do
// tipo: a cor e o sinal dizem receita ou despesa, que a categoria ja diz.
function itemDoCaixa(l, m) {
  const item = el('button', 'caixa-item');
  item.type = 'button';
  item.dataset.id = l.id;
  const rotulo = Caixa.rotuloDaCategoria(l.categoria);
  const titulo = [rotulo, l.forma !== rotulo ? l.forma : ''].filter(Boolean).join(' · ');
  const meio = el('span', 'caixa-item-meio');
  meio.appendChild(el('span', 'caixa-item-titulo', titulo));
  const detalhe = [l.litros ? `${String(l.litros).replace('.', ',')} litros` : '', l.rota, l.obs].filter(Boolean).join(' · ');
  if (detalhe) meio.appendChild(el('span', 'caixa-item-detalhe', detalhe));
  const valor = !valoresVisiveis ? MASCARA
    : l.moeda === m.codigo ? Caixa.formatar(l.centavos, m.casas) : Caixa.formatarNaMoeda(l.centavos, l.moeda);
  item.appendChild(el('span', 'caixa-item-hora', l.hora || ''));
  item.appendChild(meio);
  item.appendChild(el('span', `caixa-item-valor ${l.tipo === 'despesa' ? 'valor-despesa' : 'valor-receita'}`,
    `${l.tipo === 'despesa' ? '−' : '+'} ${valor}`));
  return item;
}

// O total do mes e a isca: os dias e os lancamentos ficam para o Pro. O mes
// so com lancamentos de outra moeda tem o que mostrar ao assinar: dizer
// "Nenhum lançamento" ali escondia justo o que o Pro mostra. A nota de que o
// historico continua guardado so aparece quando ha historico, e diz onde:
// neste aparelho (trazer do servidor para um aparelho novo e da fase 2).
function desenharBloqueio(bloco, resumo, mes, mesAtual, m) {
  const nome = nomeCurtoDoMes(mes, mesAtual);
  const naMoeda = resumo.nReceitas + resumo.nDespesas;
  bloco.querySelector('.caixa-bloqueio-isca').textContent = naMoeda
    ? `${nome} fechou com ${valorNaTela(resumo.liquido, m)} de líquido.`
    : resumo.outrasMoedas ? `${nome} tem ${plural(resumo.outrasMoedas, 'lançamento', 'lançamentos')} em outra moeda.`
      : `Nenhum lançamento em ${nome.charAt(0).toLowerCase()}${nome.slice(1)}.`;
  bloco.querySelector('.caixa-bloqueio-guardados').hidden = !naMoeda && !resumo.outrasMoedas;
}

// "Faltam R$ 87,60" (num dia que ja passou, "Faltaram") ou "Meta batida!
// + R$ 12,00"; coberto, "Faltam R$ ••••". A barra fica sempre a vista: ela
// diz quanto da meta ja foi, e nao quanto ele ganhou.
const textoDaMeta = (p, ehHoje, m) => (p.batida
  ? `Meta batida!${p.passou ? ` + ${valorNaTela(p.passou, m)}` : ''}`
  : `${ehHoje ? 'Faltam' : 'Faltaram'} ${valorNaTela(p.falta, m)}`);

// Meta do dia, do liquido. Barra em ambar, e o que falta.
function desenharMeta(liquido, ehHoje, m) {
  const meta = metaDoDia();
  const editando = !$('form-meta').hidden;
  $('meta-com').hidden = !meta || editando;
  $('btn-definir-meta').hidden = !!meta || editando;
  if (!meta) return;
  const p = Caixa.progressoDaMeta(liquido, meta);
  const parte = Math.round(p.fracao * 100);
  $('meta-preenchida').style.width = `${parte}%`;
  $('meta-barra').setAttribute('aria-valuenow', String(parte));
  $('btn-mudar-meta').textContent = `meta ${valorNaTela(meta, m)}`;
  const texto = $('meta-texto');
  texto.classList.toggle('batida', p.batida);
  texto.textContent = textoDaMeta(p, ehHoje, m);
}

// O campo da meta abre no mesmo toque, com o foco: no iPhone o teclado so
// sobe se o focus() vier do proprio toque.
function abrirFormularioDaMeta() {
  const meta = metaDoDia();
  const m = moedaDoCaixa();
  $('form-meta').hidden = false;
  $('meta-com').hidden = true;
  $('btn-definir-meta').hidden = true;
  $('erro-meta').hidden = true;
  $('btn-remover-meta').hidden = !meta;
  $('meta-valor').value = meta ? Caixa.formatar(meta, m.casas) : '';
  $('meta-valor').placeholder = exemploDoValor(m.casas);
  $('meta-valor').focus();
}

function fecharFormularioDaMeta() {
  $('form-meta').hidden = true;
}

$('btn-definir-meta').addEventListener('click', abrirFormularioDaMeta);
$('btn-mudar-meta').addEventListener('click', abrirFormularioDaMeta);
$('btn-cancelar-meta').addEventListener('click', () => { fecharFormularioDaMeta(); desenharCaixa(); });
$('btn-remover-meta').addEventListener('click', () => {
  removerMetaDoDia();
  vibrar('LIGHT');
  fecharFormularioDaMeta();
  desenharCaixa();
});
$('form-meta').addEventListener('submit', (ev) => {
  ev.preventDefault();
  const m = moedaDoCaixa();
  const texto = $('meta-valor').value;
  const erro = $('erro-meta');
  const motivo = motivoValorInvalido(texto, m.codigo, m.casas, { doCaixa: true });
  if (motivo) { erro.textContent = motivo; erro.hidden = false; $('meta-valor').focus(); return; }
  if (!guardarMetaDoDia(Caixa.centavosDe(decimalDoValor(texto), m.casas))) {
    erro.textContent = MENSAGENS_DO_CAIXA.sem_sessao;
    erro.hidden = false;
    return;
  }
  vibrar('LIGHT');
  fecharFormularioDaMeta();
  desenharCaixa();
});

// Parte do dia que esta na tela ou, com a leitura do toque anterior ainda a
// caminho, do dia que ele pediu, e nao do hoje do relogio: com o Caixa
// desenhado antes da meia-noite, o "‹" levava ao proprio dia mostrado (so o
// titulo virava "Ontem"), e a seta parecia nao andar. O dia pedido vai para o
// diaDoCaixa e tambem para o diaDesenhado: hoje fica no diaDoCaixa como '', e
// o toque seguinte ao que chegava a hoje partia do dia desenhado antes deles
// ("›" "›" "›" de anteontem parava em ontem; "›" "‹" de ontem ia a anteontem).
// Assim, toques rapidos andam um dia cada, mesmo com a leitura atrasada.
function mudarDiaDoCaixa(dias) {
  const hoje = Caixa.diaLocal();
  const dia = Caixa.somarDias(diaDoCaixa || diaDesenhado || hoje, dias);
  if (dia > (ultimoDiaDoCaixa > hoje ? ultimoDiaDoCaixa : hoje) || dia < '2000-01-01') return;
  vibrar('LIGHT');
  diaDoCaixa = dia === hoje ? '' : dia;
  diaDesenhado = dia;
  fecharFormularioDaMeta();
  desenharCaixa();
}

$('btn-dia-anterior').addEventListener('click', () => mudarDiaDoCaixa(-1));
$('btn-dia-seguinte').addEventListener('click', () => mudarDiaDoCaixa(1));
$('btn-fechar-caixa').addEventListener('click', () => irParaInicio());
$('btn-abrir-mes').addEventListener('click', () => { vibrar('LIGHT'); abrirMesDoCaixa(); });
// O lancamento vai para o dia da tela. Em hoje (''), abre no dia do toque,
// com a hora de agora.
$('btn-caixa-lancamento').addEventListener('click', () => { vibrar('LIGHT'); abrirLancamento({ dia: diaDoCaixa || undefined }); });
$('caixa-lista').addEventListener('click', (ev) => {
  const item = ev.target.closest('.caixa-item[data-id]');
  if (!item) return;
  vibrar('LIGHT');
  abrirLancamentoParaEditar(item.dataset.id);
});

// "Conhecer o Pro", do dia ou do mes: "Agora não" volta para o Caixa (e a
// tela de base), e, assinando, o mes destrava na volta.
document.querySelectorAll('.caixa-conhecer-pro').forEach((botao) => botao.addEventListener('click', () => {
  vibrar('LIGHT');
  voltarDaAssinaturaParaRecibo = false;
  abrirAssinatura(MOTIVO_DO_CAIXA_NO_PRO);
}));

// O plano mudou com o Caixa na tela (ver atualizarVitrines).
function redesenharCaixaAberto() {
  if (!$('tela-caixa').hidden) desenharCaixa();
  if (!$('tela-caixa-mes').hidden) desenharMesDoCaixa();
}

// ── Caixa do mes ───────────────────────────────────────────────────────────
// Sem mes, o do dia que esta na tela (o cartao tocado diz o nome dele), como
// as setas (ver mudarDiaDoCaixa).
function abrirMesDoCaixa(mes) {
  mesDoCaixa = mes || Caixa.mesDe(diaDoCaixa || diaDesenhado || Caixa.diaLocal());
  mostrar('tela-caixa-mes');
  return desenharMesDoCaixa();
}

// A ultima leitura do mes, que o olho repinta sem ler o banco.
let mesNaTela = null;            // { lista, hoje, mes, mesFinal, m }

async function desenharMesDoCaixa() {
  const vez = ++desenhosDoMes;
  const hoje = Caixa.diaLocal();
  let lista = [];
  try { lista = await listarLancamentos(); } catch { /* banco local com defeito: o mes aparece vazio */ }
  if (vez !== desenhosDoMes) return;
  // Ate o mes atual, ou o do lancamento com data adiantada (ver diaFinalDoCaixa).
  const fim = diaFinalDoCaixa(lista, hoje);
  ultimoDiaDoCaixa = fim;
  const mesFinal = Caixa.mesDe(fim);
  const mes = mesDoCaixa && mesDoCaixa <= mesFinal ? mesDoCaixa : Caixa.mesDe(hoje);
  mesDoCaixa = mes;
  mesNaTela = { lista, hoje, mes, mesFinal, m: moedaDoCaixa() };
  pintarMesDoCaixa();
}

// Esvaziados antes de cada pintura, como os do dia (ver VALORES_DO_DIA).
const VALORES_DO_MES = ['mes-liquido', 'mes-media', 'mes-receitas', 'mes-despesas'];

function pintarMesDoCaixa() {
  if (!mesNaTela) return;
  const { lista, hoje, mes, mesFinal, m } = mesNaTela;
  const mesAtual = Caixa.mesDe(hoje);
  VALORES_DO_MES.forEach((id) => { $(id).textContent = ''; });
  ['mes-cat-despesas', 'mes-cat-receitas', 'mes-dias'].forEach((id) => trocarFilhos($(id), []));
  $('mes-bloqueio').querySelector('.caixa-bloqueio-isca').textContent = '';
  $('mes-titulo').textContent = nomeDoMesComMaiuscula(mes);
  $('btn-mes-seguinte').disabled = mes >= mesFinal;
  $('btn-mes-anterior').disabled = mes <= '2000-01';
  const r = Caixa.resumoDoMes(lista, mes, m.codigo);
  const liberado = Caixa.mesLiberado(mes, mesAtual, ehPro());
  $('mes-conteudo').hidden = !liberado;
  $('mes-bloqueio').hidden = liberado;
  if (!liberado) { desenharBloqueio($('mes-bloqueio'), r, mes, mesAtual, m); return; }

  const nome = Caixa.nomeDoMes(mes).replace(/ de \d{4}$/, '');
  $('mes-liquido').textContent = valorNaTela(r.liquido, m);
  $('mes-liquido').className = `caixa-heroi-valor ${corDoValor(r.liquido)}`;
  $('mes-liquido-rotulo').textContent = mes === mesAtual ? `líquido de ${nome} até hoje` : `líquido de ${nome}`;
  $('mes-media').textContent = r.diasTrabalhados
    ? `${plural(r.diasTrabalhados, 'dia trabalhado', 'dias trabalhados')} · média de ${valorNaTela(r.mediaPorDia, m)} por dia`
    : 'Nenhum dia trabalhado';
  desenharTotal($('mes-receitas'), 'receita', r.receitas, m);
  desenharTotal($('mes-despesas'), 'despesa', r.despesas, m);
  $('mes-n-receitas').textContent = plural(r.nReceitas, 'lançamento', 'lançamentos');
  $('mes-n-despesas').textContent = plural(r.nDespesas, 'lançamento', 'lançamentos');
  notaDeOutrasMoedas($('mes-outras-moedas'), r.outrasMoedas);

  trocarFilhos($('mes-cat-despesas'), r.porCategoria.despesa.map((c) => linhaDeCategoria(c, 'despesa', m)));
  trocarFilhos($('mes-cat-receitas'), r.porCategoria.receita.map((c) => linhaDeCategoria(c, 'receita', m)));
  trocarFilhos($('mes-dias'), r.porDia.map((d) => linhaDeDia(d, hoje, m)));
  $('mes-bloco-despesas').hidden = !r.porCategoria.despesa.length;
  $('mes-bloco-receitas').hidden = !r.porCategoria.receita.length;
  $('mes-bloco-dias').hidden = !r.porDia.length;
  // O mes so com lancamentos de outra moeda nao e vazio: a nota acima ja diz
  // quantos sao e por que ficam fora da conta.
  $('mes-vazio').hidden = r.porDia.length > 0 || r.outrasMoedas > 0;
}

// Categoria do mes: nome, valor, a parte do total e uma barra fina com ela.
// O texto da parte e o do caixa.js ("<1%", ">99%"); a barra vai pela fracao de
// verdade, e nao pelo numero arredondado, com 1% de minimo para a pequena aparecer.
// Coberto, so o valor vira "R$ ••••": a parte e a barra dizem onde o dinheiro
// foi, e nao quanto.
function linhaDeCategoria(c, tipo, m) {
  const linha = el('div', 'caixa-categoria');
  const topo = el('div', 'caixa-categoria-linha');
  topo.appendChild(el('span', 'caixa-categoria-nome', c.rotulo));
  topo.appendChild(el('span', 'caixa-categoria-valor', valorNaTela(c.centavos, m)));
  topo.appendChild(el('span', 'caixa-categoria-parte', Caixa.textoDaParte(c.parte)));
  const barra = el('div', `caixa-categoria-barra ${tipo}`);
  const cheia = el('span');
  cheia.style.width = `${Math.max(1, Math.round((Number(c.parte) || 0) * 1000) / 10)}%`;
  barra.appendChild(cheia);
  linha.appendChild(topo);
  linha.appendChild(barra);
  return linha;
}

function linhaDeDia(d, hoje, m) {
  const botao = el('button', 'caixa-dia-item');
  botao.type = 'button';
  botao.dataset.dia = d.data;
  botao.appendChild(el('span', 'caixa-dia-item-nome', tituloDoDia(d.data, hoje)));
  botao.appendChild(el('span', `caixa-dia-item-valor ${corDoValor(d.liquido)}`, valorNaTela(d.liquido, m)));
  const seta = el('span', 'caixa-seta-fim', '›');
  seta.setAttribute('aria-hidden', 'true');
  botao.appendChild(seta);
  return botao;
}

function mudarMesDoCaixa(passo) {
  const hoje = Caixa.diaLocal();
  const mesAtual = Caixa.mesDe(hoje);
  const atual = mesDoCaixa || mesAtual;
  const mes = passo < 0 ? Caixa.mesAnterior(atual) : Caixa.mesSeguinte(atual);
  if (mes > Caixa.mesDe(ultimoDiaDoCaixa > hoje ? ultimoDiaDoCaixa : hoje) || mes < '2000-01') return;
  vibrar('LIGHT');
  mesDoCaixa = mes;
  desenharMesDoCaixa();
}

$('btn-mes-anterior').addEventListener('click', () => mudarMesDoCaixa(-1));
$('btn-mes-seguinte').addEventListener('click', () => mudarMesDoCaixa(1));
// Voltar leva ao dia que estava aberto, e nao a hoje.
$('btn-fechar-mes').addEventListener('click', () => abrirCaixa(diaDoCaixa));
$('mes-dias').addEventListener('click', (ev) => {
  const botao = ev.target.closest('.caixa-dia-item[data-dia]');
  if (!botao) return;
  vibrar('LIGHT');
  abrirCaixa(botao.dataset.dia);
});

// ── Lancamento ─────────────────────────────────────────────────────────────
let lancamentoAberto = null;     // o que esta sendo editado; null = novo
let tipoNaTela = 'despesa';
let categoriaNaTela = '';
// A categoria de cada tipo enquanto a tela esta aberta: o toque sem querer em
// "Despesa" e a volta a "Receita" devolvem a "Gorjeta" que estava marcada. Sem
// isto a volta marcava "Corrida" sozinha, e o Salvar gravava a troca calado.
let categoriaDoTipo = {};
let horaAutomatica = true;       // a hora e a que o app pos: acompanha a data
// Toque duplo no Salvar (o aparelho engasga, o motorista insiste) gravava dois
// lancamentos iguais com ids diferentes. Mesma trava do emitindo do recibo.
let salvandoLancamento = false;
let apagarArmadoAte = 0;
let desarmaApagar = null;

function desenharCategorias() {
  trocarFilhos($('l-categorias'), Caixa.CATEGORIAS[tipoNaTela].map((c) => {
    const botao = el('button', 'categoria', c.rotulo);
    botao.type = 'button';
    botao.dataset.categoria = c.id;
    botao.setAttribute('aria-pressed', String(c.id === categoriaNaTela));
    return botao;
  }));
  $('campo-l-litros').hidden = !(tipoNaTela === 'despesa' && categoriaNaTela === 'combustivel');
}

// Na receita, a forma de pagamento fica a vista (Pix, dinheiro ou cartao e o
// que ele confere no fim do dia); na despesa, dentro de "Mais detalhes". E o
// mesmo campo, que muda de lugar com o tipo.
function posicionarForma() {
  const lugar = $(tipoNaTela === 'receita' ? 'lugar-forma-receita' : 'lugar-forma-despesa');
  if ($('campo-l-forma').parentNode !== lugar) lugar.appendChild($('campo-l-forma'));
}

// Receita ja vem como corrida (e quase sempre). Despesa comeca sem nenhuma, e
// pede para escolher: uma categoria marcada sozinha seria guardada calada.
function escolherTipo(tipo, categoria) {
  tipoNaTela = tipo;
  $('tipo-receita').setAttribute('aria-checked', String(tipo === 'receita'));
  $('tipo-despesa').setAttribute('aria-checked', String(tipo === 'despesa'));
  categoriaNaTela = categoria !== undefined ? categoria : tipo === 'receita' ? 'corrida' : '';
  desenharCategorias();
  posicionarForma();
  // O novo e "Novo lançamento" nos dois tipos: o tipo esta no segmento logo
  // abaixo, e o titulo nao muda com o toque nele.
  $('titulo-lancamento').textContent = lancamentoAberto ? `Editar ${tipo}` : 'Novo lançamento';
}

function trocarTipo(tipo) {
  if (tipo === tipoNaTela) return;
  // Recibo e corrida sao sempre receita (Caixa.tipoFixo): o segmento fica
  // desligado (travarTipo), e isto segura qualquer outro caminho.
  if (Caixa.tipoFixo(lancamentoAberto)) return;
  vibrar('LIGHT');
  categoriaDoTipo[tipoNaTela] = categoriaNaTela;
  escolherTipo(tipo, categoriaDoTipo[tipo]);
  if (!lancamentoAberto) $('l-forma').value = tipo === 'receita' ? ultimaForma() : '';
  $('erro-lancamento').hidden = true;
  // A despesa nova e o "+ Lançamento" e um toque em "Despesa". No Android o
  // botao tocado fica com o foco, e o teclado que o "+ Lançamento" abriu
  // descia: sem valor digitado, o foco volta ao valor no mesmo toque (no
  // iPhone, so assim o teclado sobe), como no "+ Despesa" de antes.
  if (!lancamentoAberto && !$('l-valor').value) $('l-valor').focus();
}

// O que veio de recibo ou de corrida nao troca de tipo: o outro segmento fica
// desligado, a vista, e nao escondido (ele entende que nao da, e por que).
function travarTipo(l) {
  const fixo = Caixa.tipoFixo(l);
  $('tipo-receita').disabled = fixo && l.tipo !== 'receita';
  $('tipo-despesa').disabled = fixo && l.tipo !== 'despesa';
}

function desarmarApagar() {
  apagarArmadoAte = 0;
  clearTimeout(desarmaApagar);
  $('btn-apagar-lancamento').textContent = 'Apagar lançamento';
}

// O que vale para o novo e para o editado: sem erro, sem o "apagar" armado,
// "Mais detalhes" fechado e as linhas do recibo escondidas ate se saber.
function prepararLancamento() {
  $('erro-lancamento').hidden = true;
  desarmarApagar();
  $('l-mais').open = false;
  ['btn-l-recibo', 'l-dica-recibo', 'l-rota', 'l-recusado'].forEach((id) => { $(id).hidden = true; });
  travarTipo(lancamentoAberto);
  mostrarMoedaDoLancamento();
  limitarDataDoLancamento();
}

// Ate hoje (ver Caixa.erroDoLancamento) e, no Gratis, so este mes: o mes
// anterior e do Pro, e o lancamento posto la sumia no bloqueio, sem como
// corrigir nem apagar. E a regra que ja esconde os botoes de lancar no dia
// bloqueado; o submit confere de novo (o seletor do sistema pode deixar passar).
// A receita de um recibo com data adiante vai ate a data dela: o recibo nao tem
// teto, e corrigir o valor nao pode obrigar a trocar o dia.
// Sempre pelo relogio de agora, e nao so ao abrir: o formulario aberto antes
// da meia-noite do dia 30 ficava com o calendario preso em novembro, e no
// Gratis o Salvar pedia um dia de dezembro que o calendario nao oferecia.
function limitarDataDoLancamento() {
  const hoje = Caixa.diaLocal();
  const l = lancamentoAberto;
  const adiante = l && l.origem === 'recibo' && Caixa.dataReal(l.data) && l.data > hoje ? l.data : '';
  $('l-data').max = adiante || hoje;
  $('l-data').min = ehPro() ? '2000-01-01' : `${Caixa.mesDe(hoje)}-01`;
}

// O valor e digitado na moeda do lancamento: o editado e o dele (o recibo de
// antes de o motorista trocar a moeda no site continua em reais), e o novo, a
// de agora. De outra moeda vai o codigo ("BRL", "CLP"), e nao o simbolo: o
// "$" serve a cinco moedas, e o "R$ 58,00" aparecia como "$ 58,00", convidando
// a "corrigir" para 58.000,00 — gravados em reais.
function mostrarMoedaDoLancamento() {
  const m = moedaDoCaixa();
  const l = lancamentoAberto;
  $('l-simbolo').textContent = l && l.moeda && l.moeda !== m.codigo ? l.moeda : m.simbolo;
}

// Novo lancamento. Abre em Receita, com "Corrida": e a corrida feita sem o
// app, o lancamento a mao mais comum; a despesa e um toque em "Despesa". O
// foco vai para o valor no mesmo toque do "+ Lançamento": no iPhone, um
// focus() depois de um await nao sobe o teclado. Por isso nada aqui espera o banco.
function abrirLancamento({ tipo = 'receita', dia } = {}) {
  lancamentoAberto = null;
  categoriaDoTipo = {};
  prepararLancamento();
  const hoje = Caixa.diaLocal();
  const data = dia && dia <= hoje ? dia : hoje;
  $('l-valor').value = '';
  $('l-valor').placeholder = exemploDoValor(moedaDoCaixa().casas);
  $('l-litros').value = '';
  $('l-obs').value = '';
  // Do dia aberto no Caixa (ou hoje); a hora so quando e hoje: num dia que
  // ja passou, "agora" seria uma hora inventada.
  $('l-data').value = data;
  $('l-hora').value = data === hoje ? Caixa.horaLocal() : '';
  horaAutomatica = true;
  $('btn-apagar-lancamento').hidden = true;
  escolherTipo(tipo);
  $('l-forma').value = tipo === 'receita' ? ultimaForma() : '';
  mostrar('tela-lancamento');
  $('l-valor').focus();
}

async function abrirLancamentoParaEditar(id) {
  let l = null;
  try { l = await buscarLancamento(id); } catch { /* banco local com defeito */ }
  if (!l || l.apagado) return;
  lancamentoAberto = l;
  categoriaDoTipo = { [l.tipo]: l.categoria };
  prepararLancamento();
  $('l-valor').value = Caixa.formatar(l.centavos, Caixa.casasDaMoeda(l.moeda));
  $('l-valor').placeholder = exemploDoValor(Caixa.casasDaMoeda(l.moeda));
  $('l-litros').value = l.litros ? String(l.litros).replace('.', ',') : '';
  $('l-obs').value = l.obs || '';
  $('l-data').value = l.data;
  $('l-hora').value = l.hora || '';
  horaAutomatica = false;
  escolherTipo(l.tipo, l.categoria);
  // Forma que esta versao nao conhece (de uma versao futura): entra na lista,
  // senao o Salvar a apagaria sem ele ter mexido.
  const forma = $('l-forma');
  if (l.forma && ![...forma.options].some((o) => o.value === l.forma)) forma.appendChild(new Option(l.forma, l.forma));
  forma.value = l.forma || '';
  $('btn-apagar-lancamento').hidden = false;
  $('l-recusado').hidden = !l.recusado;
  mostrar('tela-lancamento');
  if (l.origem === 'recibo' && l.rid) {
    $('l-dica-recibo').hidden = false;
    let recibo = null;
    try { recibo = (await listarRecibos()).find((r) => r.rid === l.rid) || null; } catch { /* sem o atalho */ }
    if (!recibo || lancamentoAberto !== l || $('tela-lancamento').hidden) return;
    const d = recibo.dados || {};
    const [ano, mes, dd] = String(d.data || '').split('-');
    const quando = dd ? `${dd}/${mes}${ano === Caixa.diaLocal().slice(0, 4) ? '' : `/${ano}`}` : '';
    $('btn-l-recibo').textContent = `Do recibo${quando ? ` de ${quando}` : ''}${d.hora ? ` às ${d.hora}` : ''} ›`;
    $('btn-l-recibo').dataset.rid = l.rid;
    $('btn-l-recibo').hidden = false;
  } else if (l.rota) {
    $('l-rota').textContent = `Corrida: ${l.rota}`;
    $('l-rota').hidden = false;
  }
}

$('tipo-receita').addEventListener('click', () => trocarTipo('receita'));
$('tipo-despesa').addEventListener('click', () => trocarTipo('despesa'));
$('l-categorias').addEventListener('click', (ev) => {
  const botao = ev.target.closest('.categoria[data-categoria]');
  if (!botao) return;
  vibrar('LIGHT');
  categoriaNaTela = botao.dataset.categoria;
  $('l-categorias').querySelectorAll('.categoria').forEach((b) => {
    b.setAttribute('aria-pressed', String(b === botao));
  });
  $('campo-l-litros').hidden = !(tipoNaTela === 'despesa' && categoriaNaTela === 'combustivel');
  $('erro-lancamento').hidden = true;
});
$('l-data').addEventListener('change', () => {
  if (horaAutomatica) $('l-hora').value = $('l-data').value === Caixa.diaLocal() ? Caixa.horaLocal() : '';
});
// O calendario do sistema le o min e o max quando abre (no Android, logo
// depois do toque): o formulario que ficou aberto de um dia para o outro
// passa a oferecer o hoje de agora. A data escolhida fica como esta.
['focus', 'click'].forEach((ev) => $('l-data').addEventListener(ev, limitarDataDoLancamento));
$('l-hora').addEventListener('input', () => { horaAutomatica = false; });
$('btn-fechar-lancamento').addEventListener('click', () => { desarmarApagar(); voltarParaBase(); });

$('btn-l-recibo').addEventListener('click', async () => {
  const rid = $('btn-l-recibo').dataset.rid;
  const recibo = (await listarRecibos()).find((r) => r.rid === rid);
  if (!recibo) return;
  vibrar('LIGHT');
  abrirRecibo(recibo, { doCaixa: true });
  // Como no historico: o que ainda nao subiu tenta subir antes do envio.
  if (recibo.pendente || recibo.recusado) await esperarSubir(recibo.rid);
});
$('btn-voltar-caixa').addEventListener('click', () => abrirCaixa(diaDoCaixa));

// O erro aparece logo abaixo do que ele tem de corrigir (`depoisDe`), e nao
// la embaixo, perto do Salvar: com o teclado aberto no valor, a frase ficava
// fora da vista e o toque no Salvar parecia nao fazer nada. Sem lugar certo
// (falha ao guardar), fica antes do Salvar. `campo` recebe o foco.
function erroNoLancamento(texto, { campo = null, depoisDe = campo } = {}) {
  const erro = $('erro-lancamento');
  erro.textContent = texto;
  erro.hidden = false;
  if (depoisDe) depoisDe.insertAdjacentElement('afterend', erro);
  else $('l-recusado').insertAdjacentElement('beforebegin', erro);
  // O erro de um campo de "Mais detalhes" abre o bloco: senao ele nao ve o que corrigir.
  if (depoisDe && $('l-mais').contains(depoisDe)) $('l-mais').open = true;
  if (campo) { campo.focus(); return; }
  // Sem campo para digitar (a categoria): o teclado desce, e a frase aparece.
  if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
  erro.scrollIntoView({ block: 'nearest' });
}

$('form-lancamento').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  if (salvandoLancamento) return;
  $('erro-lancamento').hidden = true;
  // Com o relogio de agora (ver limitarDataDoLancamento): passada a meia-noite
  // do ultimo dia do mes, o erro do Gratis abaixo abre a data com o calendario
  // ja no mes novo, onde ha dia para escolher.
  limitarDataDoLancamento();
  const editando = lancamentoAberto;
  const moeda = editando ? editando.moeda : moedaDoCaixa().codigo;
  const casas = Caixa.casasDaMoeda(moeda);
  const texto = $('l-valor').value;
  const motivo = motivoValorInvalido(texto, moeda, casas, { doCaixa: true });
  if (motivo) { erroNoLancamento(motivo, { campo: $('l-valor') }); return; }
  if (!categoriaNaTela) { erroNoLancamento('Escolha a categoria.', { depoisDe: $('l-categorias') }); return; }
  const combustivel = tipoNaTela === 'despesa' && categoriaNaTela === 'combustivel';
  const litros = combustivel ? $('l-litros').value : '';
  if (Caixa.litrosDe(litros) === null) { erroNoLancamento(MENSAGENS_DO_CAIXA.litros_invalido, { campo: $('l-litros') }); return; }
  if (!Caixa.dataReal($('l-data').value)) {
    erroNoLancamento('Informe a data.', { campo: $('l-data'), depoisDe: $('l-data').closest('.linha') });
    return;
  }
  // No Gratis, so este mes (ver prepararLancamento). Vale tambem na edicao:
  // levar para o mes anterior um lancamento deste mes o tirava da vista.
  const mesAtual = Caixa.mesDe(Caixa.diaLocal());
  if (!Caixa.mesLiberado(Caixa.mesDe($('l-data').value), mesAtual, ehPro())) {
    erroNoLancamento(`No plano Grátis, o caixa mostra só este mês: escolha um dia de ${Caixa.nomeDoMes(mesAtual).replace(/ de \d{4}$/, '')}.`,
      { campo: $('l-data'), depoisDe: $('l-data').closest('.linha') });
    return;
  }
  const campos = {
    tipo: tipoNaTela,
    categoria: categoriaNaTela,
    centavos: Caixa.centavosDe(decimalDoValor(texto), casas),
    data: $('l-data').value,
    hora: $('l-hora').value,
    forma: $('l-forma').value,
    obs: $('l-obs').value,
    litros,
  };
  salvandoLancamento = true;
  $('btn-salvar-lancamento').disabled = true;
  try {
    const salvo = editando ? await editarLancamento(editando.id, campos) : await criarLancamento(campos);
    if (!salvo) {
      // Apagado (ou de outro motorista) enquanto a tela estava aberta.
      erroNoLancamento('Este lançamento não existe mais. Volte ao Caixa.');
      return;
    }
    if (campos.tipo === 'receita' && campos.forma) Guardado.set('caixa_forma', campos.forma);
    vibrar('LIGHT');
    lancamentoAberto = null;
    // O Caixa volta no dia do lancamento: se ele mudou a data, ve onde foi parar.
    if (telaBase === 'tela-caixa') diaDoCaixa = salvo.data === Caixa.diaLocal() ? '' : salvo.data;
    voltarParaBase();
  } catch (e) {
    // A data digitada pode passar da conferencia acima (depois de hoje, antes de 2000).
    const codigo = e && e.codigo;
    const onde = {
      valor_invalido: { campo: $('l-valor') },
      data_invalida: { campo: $('l-data'), depoisDe: $('l-data').closest('.linha') },
    }[codigo];
    erroNoLancamento(MENSAGENS_DO_CAIXA[codigo] || 'Não deu para guardar o lançamento. Tente de novo.', onde);
  } finally {
    salvandoLancamento = false;
    $('btn-salvar-lancamento').disabled = false;
  }
});

// Apagar em dois toques, sem confirm(): o primeiro arma por 4 s e troca o
// texto; so o segundo, dentro desse tempo, apaga. Apagado vira tumulo (ver
// apagarLancamento): sai dos totais e o recibo nao volta ao caixa.
$('btn-apagar-lancamento').addEventListener('click', async () => {
  const l = lancamentoAberto;
  if (!l || salvandoLancamento) return;
  if (Date.now() >= apagarArmadoAte) {
    apagarArmadoAte = Date.now() + 4000;
    $('btn-apagar-lancamento').textContent = 'Toque de novo para apagar';
    clearTimeout(desarmaApagar);
    desarmaApagar = setTimeout(desarmarApagar, 4000);
    vibrar('LIGHT');
    return;
  }
  desarmarApagar();
  salvandoLancamento = true;
  try {
    await apagarLancamento(l.id);
    vibrar('HEAVY');
    lancamentoAberto = null;
    voltarParaBase();
  } catch {
    erroNoLancamento('Não deu para apagar agora. Tente de novo.');
  } finally {
    salvandoLancamento = false;
  }
});

// ── Indicação ──────────────────────────────────────────────────────────────
//
// O codigo e o link vem do servidor com a sessao e ficam guardados: a tela
// abre sem sinal. A mensagem e a mesma do site (mensagem_de_indicacao em
// app.py): so quem indica ganha o mes de Pro, e nada de "segundos" que
// ninguem mediu. Nada aqui fala de desconto no site (Apple 3.1.1).

// O link e montado aqui, no dominio proprio, e nao o que o servidor manda:
// o dele sai da variavel APP_BASE_URL, que pode apontar para o endereco da
// API. O caminho /i/CODIGO e o mesmo do site.
const linkDeIndicacao = (codigo) => `${SITE}/i/${codigo}`;

function mensagemDeIndicacao() {
  const codigo = Guardado.get('codigo_indicacao') || '';
  const nome = ((Guardado.get('motorista') || {}).full_name || '').split(' ')[0] || 'um colega';
  return 'Oi! Uso o Recibo Táxi para dar recibo de corrida pelo celular: sai na hora, funciona '
    + 'sem internet e vai pelo WhatsApp do passageiro. É grátis para começar. Baixa por aqui '
    + `e, ao criar a conta, coloca o meu código *${codigo}* (assim eu ganho um mês de Pro): `
    + `${linkDeIndicacao(codigo)} — ${nome}`;
}

function abrirIndicacao() {
  const codigo = Guardado.get('codigo_indicacao');
  $('codigo-indicacao').textContent = codigo || '······';
  $('link-indicacao').textContent = codigo
    ? linkDeIndicacao(codigo)
    : 'Conecte à internet uma vez para o app buscar o seu código.';
  $('btn-indicar-whats').disabled = !codigo;
  $('btn-copiar-indicacao').disabled = !codigo;
  $('aviso-indicacao').hidden = true;
  fecharMenu();
  mostrar('tela-indicar');
  // Sessao de antes do codigo existir: busca agora e redesenha uma vez.
  if (!codigo) atualizarSessao().then((s) => { if (s && s.codigo_indicacao) abrirIndicacao(); });
}

// O desconto de indicacao nas lojas (INDICA70 na Apple, indicacao70 no
// Google) acabou em 2026-11-10, junto com o preco novo: o servidor nao manda
// mais `cupom_indicacao`, e o bloco saiu da tela. Quem indica ganha so o
// mes de Pro.

$('btn-indicar').addEventListener('click', () => { vibrar('LIGHT'); abrirIndicacao(); });
$('btn-ir-indicar').addEventListener('click', () => { vibrar('LIGHT'); abrirIndicacao(); });
$('btn-fechar-indicar').addEventListener('click', voltarParaBase);
$('btn-indicar-whats').addEventListener('click', () => {
  vibrar('LIGHT');
  window.open(`https://wa.me/?text=${encodeURIComponent(mensagemDeIndicacao())}`, '_blank');
});
$('btn-copiar-indicacao').addEventListener('click', async () => {
  const aviso = $('aviso-indicacao');
  try {
    const { Clipboard } = P();
    if (Clipboard) await Clipboard.write({ string: mensagemDeIndicacao() });
    else await navigator.clipboard.writeText(mensagemDeIndicacao());
    aviso.textContent = 'Mensagem copiada. Cole no grupo dos taxistas ou numa conversa.';
  } catch {
    aviso.textContent = 'Não deu para copiar. Use o botão do WhatsApp.';
  }
  aviso.hidden = false;
});

// ── Corrida ────────────────────────────────────────────────────────────────
//
// O app guarda de onde e para onde, a hora de saida e, se o motorista pediu,
// a rota que o Google estimou. No fim, leva tudo para o recibo, com a chegada
// de verdade (onde ele encerrou, pelo GPS). Com a flag do trajeto ligada, o
// caminho e gravado em segundo plano e, se ele ligar o taximetro do app, o
// valor e calculado por esse caminho. Onde o taximetro do carro e
// obrigatorio, quem mede e cobra e ele: o app so sugere, e o motorista
// confirma o valor.
//
// Fica no localStorage, e nao so na memoria: o motorista abre o Waze, o
// sistema pode fechar o app no meio do caminho, e a corrida nao pode sumir.
// Leva o id do motorista: em aparelho dividido, quem entra depois nao herda a
// corrida de quem saiu.
// O dono e o id do motorista; antes da primeira /api/sessao, o e-mail serve.
const donoAtual = () => Guardado.get('motorista_id') || emailLimpo((Guardado.get('motorista') || {}).email) || '';

// Mesmo criterio dos recibos (identidades): o dono pode estar gravado como
// id ou como e-mail. Comparar so com donoAtual() apagava a corrida do
// proprio motorista ao entrar de novo (a identidade logo apos o login e o
// e-mail, e a corrida tinha o id).
function corridaAtual() {
  const c = Guardado.get('corrida');
  const eu = identidades();
  if (c && c.motorista && eu.length && !eu.includes(String(c.motorista))) {
    Guardado.del('corrida');
    descartarTrajeto();   // prototipo do trajeto: o caminho de quem saiu nao fica para quem entra
    return null;
  }
  return c;
}
const guardarCorrida = (c) => Guardado.set('corrida', c);

// A corrida aberta com o e-mail como dono passa a levar o id quando ele chega.
function marcarDonoDaCorrida() {
  const id = Guardado.get('motorista_id');
  const c = corridaAtual();
  if (id && c && c.motorista !== String(id)) guardarCorrida({ ...c, motorista: String(id) });
}

// O rascunho (campos, posicao, estimativa) vive na memoria enquanto a corrida
// nao comecou. Apagar a corrida apaga o rascunho junto: a proxima nasce vazia.
function limparRascunhoDaCorrida() {
  $('corrida-origem').value = '';
  $('corrida-destino').value = '';
  posicao = null; cidadeAtual = ''; origemDoGps = false; rotaEstimada = null;
}
const apagarCorrida = () => {
  Guardado.del('corrida');
  limparRascunhoDaCorrida();
  descartarTrajeto();     // prototipo do trajeto: corrida apagada nao deixa ponto no aparelho
};

let posicao = null;        // {lat, lng} do GPS, para a estimativa
let cidadeAtual = '';      // onde o aparelho esta: ajuda o Google a achar o destino certo
let origemDoGps = false;   // a origem na tela veio do GPS e ninguem mexeu nela
let rotaEstimada = null;   // {km, minutos, minutos_sem_transito, chave}
let bandeira = Guardado.get('bandeira') === 2 ? 2 : 1;

async function abrirCorrida() {
  const c = corridaAtual();
  // Com corrida guardada, a tela vem dela. Sem, o rascunho em memoria fica
  // como estava: tocar em "Voltar" sem querer e entrar de novo zerava destino,
  // origem e uma estimativa ja consultada (e contada no teto do dia).
  if (c) {
    $('corrida-origem').value = c.origem || '';
    $('corrida-destino').value = c.destino || '';
    posicao = c.posicao || null;
    cidadeAtual = c.cidade || '';
    origemDoGps = !!c.origemDoGps;
    rotaEstimada = c.estimativa || null;
    if (c.bandeira) bandeira = c.bandeira;
  }
  ['erro-corrida', 'aviso-estimativa', 'dica-origem'].forEach((id) => { $(id).hidden = true; });
  desenharCorrida();
  mostrar('tela-corrida');
  // Corrida nova, sem rascunho: o passageiro costuma embarcar onde o motorista
  // esta. Vem antes do historico, e sem depender dele: se o banco local
  // falhar, a origem continua chegando pelo GPS.
  if (!c && !posicao && !$('corrida-origem').value.trim()) localizar();
  await atualizarSugestoesDeLocal().catch(() => {});
}

function desenharCorrida() {
  const c = corridaAtual();
  const andando = !!c && !c.fim;
  const encerrada = !!c && !!c.fim;
  $('titulo-corrida').textContent = encerrada ? 'Corrida encerrada' : c ? 'Corrida' : 'Nova corrida';
  $('corrida-dados').hidden = encerrada;
  $('corrida-fim').hidden = !encerrada;
  $('corrida-andamento').hidden = !andando;
  if (andando) $('corrida-andamento').textContent = `Em andamento desde as ${horaDe(c.inicio)}.`;
  $('btn-encerrar').hidden = !andando;
  $('btn-comecar').hidden = !!c;
  // Antes de sair, abrir o mapa e o passo principal; depois, e encerrar.
  $('btn-waze').className = `${andando ? 'secundario' : 'primario'} como-botao`;
  if (encerrada) { $('fim-resumo').textContent = resumoDaCorrida(c); desenharFimDaCorrida(c); }
  atualizarLinksDoMapa();
  desenharEstimativa();
  // Trajeto e taximetro do app: somem sozinhos com a flag desligada.
  desenharEstadoDoTrajeto(c);
  desenharTrajeto(encerrada ? c : null);
  desenharTaximetro();
}

function resumoDaCorrida(c) {
  const minutos = Math.max(1, Math.round((new Date(c.fim) - new Date(c.inicio)) / 60000));
  return `${destinoDoRecibo(c)} · das ${horaDe(c.inicio)} às ${horaDe(c.fim)} (${minutos} min)`;
}

// O proprio Waze procura o endereco perto de onde o motorista esta, entao vai
// so o texto digitado. Sem destino o link nao tem href: o toque explica o que
// falta, em vez de abrir o mapa vazio.
function atualizarLinksDoMapa() {
  const destino = $('corrida-destino').value.trim();
  const q = encodeURIComponent(destino);
  const links = {
    'btn-waze': `https://waze.com/ul?q=${q}&navigate=yes`,
    'btn-maps': `https://www.google.com/maps/dir/?api=1&destination=${q}&travelmode=driving&dir_action=navigate`,
  };
  for (const [id, url] of Object.entries(links)) {
    if (destino) $(id).href = url; else $(id).removeAttribute('href');
    $(id).classList.toggle('desligado', !destino);
  }
}

function erroNaCorrida(texto) {
  $('erro-corrida').textContent = texto;
  $('erro-corrida').hidden = !texto;
}

// Sincrono de proposito: o toque no Waze tira o app da tela logo em seguida,
// e a corrida tem de estar gravada antes disso.
function comecarCorrida() {
  guardarCorrida({
    motorista: donoAtual(),
    destino: $('corrida-destino').value.trim(),
    origem: $('corrida-origem').value.trim(),
    origemDoGps,
    posicao,
    cidade: cidadeAtual,
    inicio: new Date().toISOString(),
    fim: null,
    estimativa: estimativaValida() ? rotaEstimada : null,
    bandeira,
    // A escolha da chave na hora de sair (so existe com a flag do trajeto).
    taximetro: taximetroDaCorrida(null),
  });
  vibrar('HEAVY');
  desenharCorrida();
}

function destinoParaSair(acao) {
  if ($('corrida-destino').value.trim()) { erroNaCorrida(''); return true; }
  erroNaCorrida(`Digite o destino para ${acao}.`);
  $('corrida-destino').focus();
  return false;
}

// O <a> segue sozinho para o Waze ou o Maps depois deste ouvinte; o que ele
// faz e so registrar a saida, na primeira vez.
function aoAbrirMapa(ev) {
  if (!destinoParaSair('abrir o mapa')) { ev.preventDefault(); return; }
  if (!corridaAtual()) comecarCorrida();
  // Prototipo do trajeto (flag ligada): o link NAO segue sozinho. A gravacao
  // tem de estar de pe antes de o Waze cobrir o app; quem abre o mapa e o
  // sairGravando, logo depois. Com a flag desligada, tudo como na 1.8.
  if (trajetoLigado()) { ev.preventDefault(); sairGravando(ev.currentTarget.href); }
}
$('btn-waze').addEventListener('click', aoAbrirMapa);
$('btn-maps').addEventListener('click', aoAbrirMapa);
$('btn-comecar').addEventListener('click', () => {
  if (!destinoParaSair('começar')) return;
  comecarCorrida();
  gravarTrajeto();        // prototipo do trajeto; sem a flag, nao faz nada
});

// Com a corrida andando, o que muda na tela vai para a corrida guardada.
function aoEditarCorrida() {
  const c = corridaAtual();
  if (c && !c.fim) {
    Object.assign(c, {
      destino: $('corrida-destino').value.trim(),
      origem: $('corrida-origem').value.trim(),
      origemDoGps, posicao, cidade: cidadeAtual,
      estimativa: estimativaValida() ? rotaEstimada : null,
    });
    guardarCorrida(c);
  }
  atualizarLinksDoMapa();
  desenharEstimativa();
}
$('corrida-destino').addEventListener('input', () => { erroNaCorrida(''); aoEditarCorrida(); });
$('corrida-origem').addEventListener('input', () => {
  origemDoGps = false;              // o motorista corrigiu: vale o que ele digitou
  $('dica-origem').hidden = true;
  aoEditarCorrida();
});

$('btn-encerrar').addEventListener('click', () => {
  const c = corridaAtual();
  if (!c) return;
  if (!c.destino) { erroNaCorrida('Digite o destino antes de encerrar.'); return; }
  c.fim = new Date().toISOString();
  // Cada encerramento confere a chegada de novo: o de antes pode ter sido
  // outro lugar ("Voltar para a corrida").
  delete c.chegada; delete c.destino_final;
  guardarCorrida(c);
  vibrar('HEAVY');
  fecharTrajeto(c);       // trajeto: para o GPS, monta o cartao e o valor do taximetro; sem a flag, nao faz nada
  desenharCorrida();
  window.scrollTo(0, 0);
  localizarChegada();     // nao trava nada: a tela ja esta desenhada com o destino digitado
});

// Encerrou sem querer: a corrida volta a andar, com a mesma hora de saida.
$('btn-retomar').addEventListener('click', () => {
  const c = corridaAtual();
  if (c) {
    c.fim = null;
    delete c.chegada; delete c.destino_final;
    // O valor que o taximetro pos sai junto: a corrida continua, e ele muda.
    if (c.valor_do_taximetro && c.valor_cobrado === c.valor_do_taximetro) c.valor_cobrado = '';
    delete c.valor_do_taximetro;
    guardarCorrida(c);
  }
  buscaDaChegada++;       // a resposta de uma conferencia em andamento nao vale mais
  abrirCorrida();
  gravarTrajeto({ retomada: true });   // prototipo do trajeto: continua de onde parou
});

// "Não lançar" (o antigo "Sem recibo"): a corrida some, e nada vai ao caixa.
$('btn-sem-recibo').addEventListener('click', () => {
  apagarCorrida();
  vibrar('LIGHT');
  irParaInicio();
});

// O valor e a forma vao junto para o formulario, como estao na tela (vazio,
// se ele nao digitou): a forma que a tela mostra e a que o recibo leva.
$('btn-gerar-recibo').addEventListener('click', () => {
  const c = guardarFimDaCorrida() || corridaAtual();
  if (!c) { irParaInicio(); return; }
  vibrar('LIGHT');
  irParaEmitir({ daCorrida: c }).catch((e) => {
    anotarErro('gerar-recibo', e);
    erroNoFim('Não deu para abrir o recibo. Toque em "Gerar recibo" de novo.');
  });
});

// ── Fim da corrida: "Quanto cobrou?" ───────────────────────────────────────
// O valor e a forma ficam na corrida guardada a cada tecla: o sistema pode
// fechar o app entre o fim da corrida e o toque, e o que ele digitou volta.
function guardarFimDaCorrida() {
  const c = corridaAtual();
  if (!c || !c.fim) return null;
  c.valor_cobrado = $('fim-valor').value;
  c.forma = $('fim-forma').value;
  guardarCorrida(c);
  return c;
}

function erroNoFim(texto) {
  $('erro-fim').textContent = texto;
  $('erro-fim').hidden = !texto;
}

// A estimativa e so a dica de baixo: o campo nunca nasce com ela. Com o
// taximetro do app ligado, o campo nasce com o valor que ele calculou, e a
// linha de baixo diz de onde saiu; o motorista confere e pode trocar.
// Os campos so sao reescritos quando mudam: este desenho roda de novo quando
// a chegada e o trajeto ficam prontos, com o motorista talvez ja digitando.
function desenharFimDaCorrida(c) {
  const por = (id, valor) => { if ($(id).value !== valor) $(id).value = valor; };
  por('fim-valor', c.valor_cobrado || '');
  $('fim-valor').placeholder = exemploDoValor(moedaDoCaixa().casas);
  por('fim-forma', FORMAS_DE_PAGAMENTO.includes(c.forma) ? c.forma : ultimaForma());
  const faixa = faixaDaCorrida(c);
  $('fim-estimativa').textContent = faixa ? `Estimativa desta corrida: ${textoDaFaixa(faixa)}` : '';
  $('fim-estimativa').hidden = !faixa;
  const doTaximetro = linhaDoTaximetro(c);
  $('fim-taximetro').textContent = doTaximetro;
  $('fim-taximetro').hidden = !doTaximetro;
  desenharChegada(c);
  desenharCarroParado(c);
  erroNoFim('');
}

// ── Fim da corrida: a chegada de verdade ───────────────────────────────────
//
// O destino digitado e para onde o motorista ia. A corrida pode acabar antes
// (o passageiro desce no meio do caminho), e o recibo tem de dizer onde ela
// acabou. Ao encerrar, o app olha o GPS uma vez, com o app aberto (nada de
// segundo plano aqui: funciona com ou sem a flag do trajeto):
//   * parou perto do destino digitado: fica o que ele digitou, que e como ele
//     e o passageiro chamam o lugar;
//   * parou longe, ou nao deu para comparar: entra o endereco de onde parou.
// O campo e dele: pode corrigir, e um toque volta ao que digitou. A posicao
// nao fica guardada; so o texto do endereco, dentro da corrida.
const PERTO_DO_DESTINO_KM = 0.4;
let buscaDaChegada = 0;

// O que sai no recibo como chegada.
function destinoDoRecibo(c) {
  if (!c) return '';
  const escolhido = typeof c.destino_final === 'string' ? c.destino_final.trim() : '';
  return escolhido || c.destino || '';
}

function desenharChegada(c, { buscando = false } = {}) {
  const campo = $('fim-destino');
  if (campo.value.trim() !== destinoDoRecibo(c)) campo.value = destinoDoRecibo(c);
  $('fim-resumo').textContent = resumoDaCorrida(c);
  const dica = $('fim-chegada'), texto = $('fim-chegada-texto'), botao = $('btn-fim-chegada');
  const doGps = c.chegada && c.chegada.texto;
  if (buscando && !doGps) {
    texto.textContent = 'Conferindo pelo GPS onde você encerrou…';
    botao.hidden = true; dica.hidden = false;
    return;
  }
  if (!doGps || doGps === c.destino) { dica.hidden = true; return; }
  const usando = destinoDoRecibo(c) === doGps;
  texto.textContent = usando
    ? (c.chegada.longe ? 'Você encerrou longe do destino digitado: este é o endereço de onde parou, pelo GPS. '
      : 'Endereço de onde você encerrou, pelo GPS. ')
    : `Pelo GPS, você encerrou em ${doGps}. `;
  botao.textContent = usando ? 'Usar o destino digitado' : 'Usar esse endereço';
  botao.hidden = false; dica.hidden = false;
}

// Nunca pergunta permissao (no fim da corrida nao e hora) e nunca trava: sem
// GPS, sem internet para o nome da rua ou no navegador, fica o destino digitado.
async function localizarChegada() {
  const c = corridaAtual();
  const { Geolocation, NativeGeocoder } = P();
  if (!c || !c.fim || !Geolocation || !NativeGeocoder) return;
  const minha = ++buscaDaChegada;
  const fim = c.fim;
  const aindaVale = () => {
    const atual = corridaAtual();
    return minha === buscaDaChegada && atual && atual.inicio === c.inicio && atual.fim === fim ? atual : null;
  };
  desenharChegada(c, { buscando: true });
  let achado = null;
  try {
    const perm = await Geolocation.checkPermissions();
    if (perm.location === 'granted' || perm.coarseLocation === 'granted') {
      const pos = await Geolocation.getCurrentPosition({ enableHighAccuracy: true, timeout: 8000, maximumAge: 15000 });
      const aqui = { lat: pos.coords.latitude, lng: pos.coords.longitude };
      const { addresses } = await NativeGeocoder.reverseGeocode({
        latitude: aqui.lat, longitude: aqui.lng, useLocale: true, maxResults: 1,
      });
      const a = (addresses || [])[0];
      // So endereco com rua (ou o nome do lugar): bairro ou cidade sozinhos
      // dizem menos que o destino que ele digitou.
      const texto = a && (a.thoroughfare || (a.areasOfInterest || [])[0]) ? enderecoLegivel(a) : '';
      if (texto) {
        // Longe ate prova em contrario: sem conseguir achar o destino digitado
        // no mapa, vale o lugar onde o carro esta.
        let longe = true;
        try {
          const cidade = c.cidade && !c.destino.toLowerCase().includes(c.cidade.toLowerCase()) ? `, ${c.cidade}` : '';
          const ida = await NativeGeocoder.forwardGeocode({ addressString: `${c.destino}${cidade}`, useLocale: true, maxResults: 1 });
          const la = Number(((ida || {}).addresses || [])[0]?.latitude), lo = Number(((ida || {}).addresses || [])[0]?.longitude);
          if (Number.isFinite(la) && Number.isFinite(lo)) longe = distanciaKm(aqui, { lat: la, lng: lo }) > PERTO_DO_DESTINO_KM;
        } catch { /* fica longe */ }
        achado = { texto, longe };
      }
    }
  } catch { /* sem GPS ou sem o nome da rua: fica o destino digitado */ }
  const atual = aindaVale();
  if (!atual) return;
  if (achado) {
    atual.chegada = achado;
    // Se ele ja mexeu no campo enquanto o GPS respondia, vale o que ele pos.
    if (achado.longe && !atual.destino_final) atual.destino_final = achado.texto;
    guardarCorrida(atual);
  }
  if (!$('corrida-fim').hidden) desenharChegada(atual);
}

$('fim-destino').addEventListener('input', () => {
  const c = corridaAtual();
  if (!c || !c.fim) return;
  // Campo vazio volta ao destino digitado ao gerar (nunca um recibo sem chegada).
  c.destino_final = $('fim-destino').value;
  guardarCorrida(c);
  $('fim-resumo').textContent = resumoDaCorrida(c);
});
$('fim-destino').addEventListener('blur', () => {
  const c = corridaAtual();
  if (c && c.fim) desenharChegada(c);
});
$('btn-fim-chegada').addEventListener('click', () => {
  const c = corridaAtual();
  if (!c || !c.fim || !c.chegada) return;
  c.destino_final = destinoDoRecibo(c) === c.chegada.texto ? c.destino : c.chegada.texto;
  guardarCorrida(c);
  vibrar('LIGHT');
  desenharChegada(c);
});

// ── Fim da corrida: o carro parou faz tempo ────────────────────────────────
// Corrida esquecida aberta (aconteceu no teste de 03/12/2026: 7 horas). Com o
// caminho gravado, o app sabe quando o carro andou pela ultima vez e oferece
// encerrar nessa hora: a chegada do recibo e o valor do taximetro saem certos.
const PARADO_HA_MS = 10 * 60000;

function desenharCarroParado(c) {
  const r = resultadoDoTrajeto(c);
  const parou = r && r.resumo.ultimoMovimento;
  const mostra = !!parou && new Date(c.fim).getTime() - parou >= PARADO_HA_MS && parou > new Date(c.inicio).getTime();
  $('fim-parado').hidden = !mostra;
  if (!mostra) return;
  const hora = horaDe(new Date(parou).toISOString());
  $('fim-parado-texto').textContent = `Pelo GPS, o carro parou às ${hora}. `;
  $('btn-fim-parado').textContent = `Encerrar às ${hora}`;
}

$('btn-fim-parado').addEventListener('click', () => {
  const c = corridaAtual();
  const r = resultadoDoTrajeto(c);
  if (!c || !r || !r.resumo.ultimoMovimento) return;
  c.fim = new Date(r.resumo.ultimoMovimento).toISOString();
  if (c.valor_do_taximetro && c.valor_cobrado === c.valor_do_taximetro) c.valor_cobrado = '';
  delete c.valor_do_taximetro;
  guardarCorrida(c);
  vibrar('LIGHT');
  fecharTrajeto(c);       // refaz a conta ate a hora nova
  desenharCorrida();
});

$('fim-valor').addEventListener('input', () => { erroNoFim(''); guardarFimDaCorrida(); });
$('fim-forma').addEventListener('change', guardarFimDaCorrida);

// "Só lançar no caixa": a receita sem recibo, com a data e a hora da saida, o
// km da estimativa e a rota (so no aparelho). Exige o valor; a corrida some
// so depois de o lancamento estar guardado.
let lancandoCorrida = false;   // toque duplo: uma receita so

// A confirmacao sai no cartao de HOJE, mas a receita vai para o dia da saida:
// a corrida das 23h50 encerrada a 0h20 cai em ontem, e o cartao dizia
// "Nenhum lançamento hoje" logo acima de "Corrida lançada" (parecia lancada e
// nao contada; o risco era ele lancar de novo a mao). Fora de hoje, a frase
// diz o dia; e, no Gratis, que aquele mes so aparece no Pro.
function confirmacaoDaCorrida(l, m) {
  const hoje = Caixa.diaLocal();
  const valor = dinheiro(l.centavos, m);
  if (l.data === hoje) return `Corrida lançada: ${valor}`;
  const [ano, mes, dia] = String(l.data).split('-');
  const quando = l.data === Caixa.somarDias(hoje, -1) ? 'ontem' : `${dia}/${mes}${ano === hoje.slice(0, 4) ? '' : `/${ano}`}`;
  const mesAtual = Caixa.mesDe(hoje);
  const travado = !Caixa.mesLiberado(Caixa.mesDe(l.data), mesAtual, ehPro());
  return `Corrida lançada no caixa de ${quando}: ${valor}${travado ? `. ${nomeCurtoDoMes(Caixa.mesDe(l.data), mesAtual)} fica no Pro.` : ''}`;
}

$('btn-lancar-corrida').addEventListener('click', async () => {
  if (lancandoCorrida) return;
  const c = guardarFimDaCorrida();
  if (!c) { irParaInicio(); return; }
  const m = moedaDoCaixa();
  const motivo = motivoValorInvalido(c.valor_cobrado, m.codigo, m.casas, { doCaixa: true });
  if (motivo) { erroNoFim(motivo); $('fim-valor').focus(); return; }
  lancandoCorrida = true;
  try {
    // A rota do lancamento leva a chegada de verdade, como o recibo levaria.
    const l = await lancarCorridaNoCaixa({ ...c, destino: destinoDoRecibo(c) }, {
      centavos: Caixa.centavosDe(decimalDoValor(c.valor_cobrado), m.casas), forma: c.forma,
    });
    Guardado.set('caixa_forma', c.forma);
    apagarCorrida();
    vibrar('HEAVY');
    confirmacaoDoInicio = { texto: confirmacaoDaCorrida(l, m), dia: l.data, ate: Date.now() + 5000 };
    irParaInicio();
  } catch (e) {
    erroNoFim(MENSAGENS_DO_CAIXA[e && e.codigo] || 'Não deu para lançar no caixa. Tente de novo.');
  } finally {
    lancandoCorrida = false;
  }
});

$('btn-corrida-voltar').addEventListener('click', irParaInicio);

// ── Trajeto pelo GPS ───────────────────────────────────────────────────────
//
// Com window.TRAJETO_PROTOTIPO ligada (config.js), o app grava o caminho da
// corrida com o Waze ou o Maps na frente e, ao encerrar, mostra o cartao
// "Trajeto da corrida". As contas e o gravador estao no trajeto.js. Do que e
// gravado, so o traco sem as pontas sai do aparelho, dentro do recibo, e so
// com a caixa "Mostrar o trajeto no recibo" marcada. O mesmo caminho serve ao
// taximetro do app (mais abaixo) e ao km do recibo.
//
// Com a flag DESLIGADA (o padrao), toda funcao daqui volta na primeira linha:
// o app e a 1.8, e o plugin de localizacao em segundo plano nem e chamado.
//
// So declaracoes de funcao, sem let nem const soltos: o corridaAtual() chama
// o descartarTrajeto() e pode rodar antes de o arquivo chegar ate aqui.
function trajetoLigado() {
  return !!(window.TRAJETO_PROTOTIPO && window.Trajeto && nativo() && P().BackgroundGeolocation);
}

// O que a tela precisa lembrar: o resultado da ultima tentativa de gravar, se
// o mapa esta para abrir, e se o cartao mostra o traco inteiro.
function memoriaDoTrajeto() {
  if (!memoriaDoTrajeto.m) memoriaDoTrajeto.m = { ultimo: null, ligando: null, saindo: false, fechando: null, tentados: {}, inteiro: false };
  return memoriaDoTrajeto.m;
}

function gravador() {
  if (!gravador.unico) {
    gravador.unico = Trajeto.criarGravador({
      plugin: P().BackgroundGeolocation,
      guardar: Guardado,
      // No Android, e a notificacao do servico em primeiro plano: fica a vista
      // enquanto grava, e o toque nela volta ao app.
      textos: { titulo: 'Recibo Táxi', mensagem: 'Gravando o trajeto da corrida. Toque para voltar e encerrar.' },
    });
    // Parada de seguranca (corrida esquecida aberta): a tela passa a dizer.
    gravador.unico.aoPararSozinho((motivo) => {
      const c = corridaAtual();
      if (c) memoriaDoTrajeto().ultimo = { corrida: c.inicio, ok: false, motivo };
      desenharEstadoDoTrajeto(c);
    });
  }
  return gravador.unico;
}

// A permissao e pedida pelo @capacitor/geolocation, como no resto do app, e
// fica em "Durante o uso". O plugin de segundo plano NUNCA pede localizacao
// (requestPermissions:false no start): no iPhone ele pediria "Sempre".
// `pedir` false (ao reabrir o app): so confere, sem mostrar pergunta.
async function permissaoParaOTrajeto(pedir) {
  const { Geolocation, BackgroundGeolocation } = P();
  if (!Geolocation) return { pode: false, motivo: 'sem_plugin' };
  try {
    let perm = await Geolocation.checkPermissions();
    if (pedir && ['prompt', 'prompt-with-rationale'].includes(perm.location)) {
      perm = await Geolocation.requestPermissions({ permissions: ['location'] });
    }
    if (perm.location !== 'granted') {
      // Para a origem do recibo a aproximada serve; para o caminho, nao. No
      // Android o plugin usa o GPS, que exige a precisa, e falha calado.
      return { pode: false, motivo: perm.coarseLocation === 'granted' ? 'localizacao_aproximada' : 'sem_permissao' };
    }
  } catch {
    return { pode: false, motivo: 'sem_permissao' };
  }
  // Android 13+: sem esta permissao o servico roda, mas a notificacao so
  // aparece no Gerenciador de tarefas. Uma pergunta so, na primeira corrida;
  // se ele recusar, a gravacao segue.
  if (pedir && plataforma() === 'android' && !Guardado.get('trajeto_pediu_aviso')) {
    try {
      const n = await BackgroundGeolocation.checkPermissions();
      if (n && n.notification === 'prompt') {
        Guardado.set('trajeto_pediu_aviso', true);
        await BackgroundGeolocation.requestPermissions({ permissions: ['notification'] });
      }
    } catch { /* sem a pergunta; grava do mesmo jeito */ }
  }
  // No iPhone nao da para saber aqui se a "Localização precisa" esta ligada:
  // o trajeto.js descobre pela precisao dos pontos.
  return { pode: true, precisao: plataforma() === 'android' ? 'precisa' : 'desconhecida' };
}

// Liga a gravacao da corrida em andamento. Nunca rejeita. Devolve {ok, motivo}.
function gravarTrajeto({ retomada = false, pedir = true } = {}) {
  if (!trajetoLigado()) return Promise.resolve({ ok: false, motivo: 'desligado' });
  const m = memoriaDoTrajeto();
  if (m.ligando) return m.ligando;
  m.ligando = (async () => {
    const c = corridaAtual();
    if (!c || c.fim) return { ok: false, motivo: 'sem_corrida' };
    const g = gravador();
    if (g.gravando() === c.inicio) return { ok: true, ja: true };
    let r;
    try {
      const perm = await permissaoParaOTrajeto(pedir);
      if (!perm.pode) {
        g.anotarFalha(c.inicio, perm.motivo, { plataforma: plataforma() });
        r = { ok: false, motivo: perm.motivo };
      } else {
        r = await Promise.race([
          g.iniciar(c.inicio, {
            retomada: retomada || g.temGravacao(c.inicio), precisao: perm.precisao, plataforma: plataforma(),
          }),
          // O mapa nunca espera mais que isto pela gravacao.
          new Promise((ok) => { setTimeout(() => ok({ ok: false, motivo: 'demorou' }), 2500); }),
        ]);
      }
    } catch (e) {
      r = { ok: false, motivo: 'erro' };
    }
    m.ultimo = { corrida: c.inicio, ...r };
    return r;
  })().finally(() => {
    m.ligando = null;
    desenharEstadoDoTrajeto(corridaAtual());
  });
  return m.ligando;
}

// Navegacao simples para fora da origem: o Capacitor entrega ao sistema, que
// abre o Waze ou o Maps por cima do app, como o <a> fazia. Nao e window.open:
// depois de um await a WKWebView trataria como popup e engoliria o toque.
function sairParaOMapa(url) {
  window.location.assign(url);
}

// ARMADILHA (Android 14+): o servico em primeiro plano de localizacao so pode
// nascer com o app na tela. O <a> do Waze tirava o app da tela no mesmo
// instante do toque; aqui o mapa so abre depois de a gravacao estar de pe (ou
// de ela desistir: gravar e um extra, e nunca segura a corrida).
function sairGravando(url) {
  const m = memoriaDoTrajeto();
  if (m.saindo) return;             // toque duplo: um mapa so
  m.saindo = true;
  gravarTrajeto()
    // No Android, mais um instante para o servico se promover a primeiro
    // plano (startForeground) antes de a tela do app sair.
    .then((r) => (r.ok && !r.ja && plataforma() === 'android'
      ? new Promise((ok) => { setTimeout(ok, 300); }) : null))
    .catch(() => {})
    .finally(() => { m.saindo = false; sairParaOMapa(url); });
}

function motivoDoTrajeto(motivo) {
  const textos = {
    sem_permissao: 'sem permissão de localização',
    localizacao_aproximada: 'a localização está como aproximada (o caminho precisa da precisa)',
    NOT_AUTHORIZED: 'o aparelho negou a localização (confira a permissão e se o GPS está ligado)',
    limite_de_tempo: `a corrida passou de ${Trajeto.PADRAO.limiteHoras} horas`,
    demorou: 'o GPS demorou para responder',
    sem_gravacao: 'a gravação não chegou a começar',
    sem_plugin: 'este aparelho não tem o gravador',
  };
  return textos[motivo] || `erro (${String(motivo).slice(0, 40)})`;
}

function desenharEstadoDoTrajeto(c) {
  const el = $('trajeto-estado');
  if (!trajetoLigado() || !c || c.fim) { el.hidden = true; return; }
  const m = memoriaDoTrajeto();
  let texto = '';
  if (gravador().gravando() === c.inicio) texto = 'Gravando o trajeto pelo GPS.';
  else if (m.ultimo && m.ultimo.corrida === c.inicio && !m.ultimo.ok) texto = `Trajeto sem gravar: ${motivoDoTrajeto(m.ultimo.motivo)}.`;
  el.textContent = texto;
  el.hidden = !texto;
}

// Para o GPS e monta o resultado. O cartao e redesenhado quando termina.
function fecharTrajeto(c) {
  if (!trajetoLigado() || !c || !c.fim) return;
  const m = memoriaDoTrajeto();
  if (m.fechando === c.inicio) return;
  m.fechando = c.inicio;
  m.tentados[`${c.inicio}|${c.fim}`] = true;
  gravador().fechar(c.inicio, {
    fim: new Date(c.fim).getTime(),
    kmGoogle: c.estimativa ? c.estimativa.km : null,
    // Com o taximetro do app ligado, a conta sai junto com o trajeto.
    tarifa: c.taximetro ? tarifa() : null,
    bandeira: c.bandeira || 1,
  }).then((r) => { if (r) anotarNoHistoricoDoTrajeto(r); })
    .catch(() => {})
    .finally(() => {
      m.fechando = null;
      const atual = corridaAtual();
      if (!atual || atual.inicio !== c.inicio || !atual.fim) return;
      aplicarTaximetro(atual);
      desenharTrajeto(atual);
      // O valor, a linha do taximetro e o aviso do carro parado dependem do resultado.
      if (!$('corrida-fim').hidden) desenharFimDaCorrida(atual);
    });
}

// O resultado do trajeto DESTE fim da corrida, ou null (flag desligada,
// corrida aberta, ainda fechando, ou resultado de um fim anterior).
function resultadoDoTrajeto(c) {
  if (!trajetoLigado() || !c || !c.fim) return null;
  const r = gravador().resultado(c.inicio);
  return r && r.resumo && r.resumo.fim === new Date(c.fim).getTime() ? r : null;
}

// O traco que pode ir no recibo: gravou, a localizacao era a precisa, sobrou
// caminho depois dos cortes e o motorista nao desmarcou a caixa. '' se nao.
function trajetoParaORecibo(c = corridaAtual()) {
  const r = resultadoDoTrajeto(c);
  if (!r || c.trajeto_no_recibo === false || r.resumo.precisao === 'aproximada') return '';
  return Trajeto.doRecibo(r.exibido).length >= 2 ? r.exibido : '';
}

// O km que o GPS mediu nesta corrida, pronto para o campo do recibo ("5,2"),
// ou '' (sem caminho, localizacao aproximada, ou curto demais para arredondar).
function kmMedidoDaCorrida(c) {
  const r = resultadoDoTrajeto(c);
  if (!r || r.resumo.pontos.filtrados < 2 || r.resumo.precisao === 'aproximada') return '';
  return kmNormalizado(String(r.resumo.km)) || '';
}

// So os numeros das ultimas corridas, sem coordenada nenhuma: e o que o
// "Enviar diagnóstico" manda, para comparar aparelhos e dias.
function anotarNoHistoricoDoTrajeto(r) {
  const lista = (Guardado.get('trajeto_historico') || []).filter((x) => x && x.corrida !== r.corrida);
  lista.unshift({ corrida: r.corrida, resumo: r.resumo });
  Guardado.set('trajeto_historico', lista.slice(0, 20));
}

function linhasDoTrajeto(s) {
  const km = (n) => `${kmBR(n)} km`;
  const linhas = [];
  linhas.push(['Km pelo GPS', s.pontos.filtrados >= 2 ? `${km(s.km)} (aproximado)` : 'sem pontos']);
  if (s.kmGoogle !== null && s.kmGoogle > 0) {
    const dif = s.pontos.filtrados >= 2 ? Math.round(((s.km - s.kmGoogle) / s.kmGoogle) * 100) : null;
    linhas.push(['Rota estimada', `${km(s.kmGoogle)}${dif === null ? '' : ` (GPS ${dif > 0 ? '+' : ''}${dif}%)`}`, 'google']);
  }
  linhas.push(['Duração', `${Math.max(1, Math.round(s.duracaoS / 60))} min`]);
  if (s.taximetro) {
    const x = s.taximetro;
    linhas.push(['Taxímetro', `${x.valor.toFixed(2).replace('.', ',')} · bandeira ${x.bandeira} · ${km(x.kmCobrado)} cobrados · ${
      Math.round(x.segundosParado / 60)} min parado · transição ${String(x.transicaoKmh).replace('.', ',')} km/h`]);
  }
  linhas.push(['Pontos', `${s.pontos.filtrados} no caminho · ${s.pontos.traco} no traço · ${s.pontos.exibidos} exibidos`]);
  linhas.push(['Recebidos', `${s.pontos.log} no log do aparelho · ${s.pontos.js} pela tela`]);
  const d = s.descartes;
  linhas.push(['Descartados', `${d.imprecisos} imprecisos · ${d.parados} parados · ${d.saltos} saltos`]);
  linhas.push(['Precisão média', `${s.precisaoMediaM === null ? 'sem dado' : `${s.precisaoMediaM} m`} · localização ${
    { precisa: 'precisa', aproximada: 'APROXIMADA', desconhecida: 'não conferida' }[s.precisao] || s.precisao}`]);
  linhas.push(['Buracos', s.buracos
    ? `${s.buracos} · maior de ${s.maiorBuracoS} s · ${km(s.kmEmBuracos)} sem gravar` : 'nenhum']);
  linhas.push(['Maior intervalo', `${s.maiorIntervaloS} s entre dois pontos`]);
  linhas.push(['Tamanho', `${s.tamanho.exibido} caracteres (inteiro: ${s.tamanho.traco})`]);
  if (s.retomadas) linhas.push(['Retomadas', String(s.retomadas)]);
  if (s.erros.length) linhas.push(['Avisos', s.erros.map(motivoDoTrajeto).join('; ')]);
  if (!s.logLido) linhas.push(['Log do aparelho', 'não deu para ler']);
  if (s.cheio) linhas.push(['Limite', 'o teto de pontos foi atingido']);
  return linhas;
}

function avisoDoTrajeto(r, inteiro) {
  const s = r.resumo;
  if (s.pontos.filtrados < 2) {
    const motivo = s.erros.length ? motivoDoTrajeto(s.erros[s.erros.length - 1]) : 'nenhum ponto do GPS chegou';
    return `O caminho não foi gravado: ${motivo}.`;
  }
  if (s.precisao === 'aproximada') return 'A localização parece estar como aproximada: o desenho não vale.';
  if (!inteiro && s.pontos.exibidos < 2) return 'Corrida curta: sem as pontas, não sobra caminho para mostrar.';
  if (s.buracos) return `Trajeto parcial: ${s.buracos === 1 ? '1 trecho' : `${s.buracos} trechos`} sem gravação.`;
  return '';
}

function desenharTrajeto(c) {
  const cartao = $('trajeto-cartao');
  if (!trajetoLigado() || !c || !c.fim) { cartao.hidden = true; return; }
  cartao.hidden = false;
  const m = memoriaDoTrajeto();
  const aviso = $('trajeto-aviso'), quadro = $('trajeto-quadro'), numeros = $('trajeto-numeros');
  const guardado = gravador().resultado(c.inicio);
  // Depois de "Voltar para a corrida" e de encerrar de novo, o resultado
  // guardado e o do primeiro fim: so vale o que foi fechado neste fim.
  const r = guardado && guardado.resumo.fim === new Date(c.fim).getTime() ? guardado : null;
  if (!r) {
    const chave = `${c.inicio}|${c.fim}`;
    // App reaberto com a corrida ja encerrada e sem resultado: fecha agora.
    if (m.fechando !== c.inicio && !m.tentados[chave]) fecharTrajeto(c);
    aviso.textContent = m.fechando === c.inicio ? 'Lendo o trajeto gravado…' : 'Não deu para ler o trajeto gravado.';
    aviso.hidden = false;
    quadro.hidden = true;
    numeros.textContent = '';
    $('btn-trajeto-inteiro').hidden = true;
    $('btn-trajeto-enviar').hidden = true;
    $('trajeto-mostrar-linha').hidden = true;
    return;
  }

  // So aparece quando ha o que mostrar: o mesmo criterio do que vai no recibo.
  $('trajeto-mostrar-linha').hidden = r.resumo.precisao === 'aproximada' || Trajeto.doRecibo(r.exibido).length < 2;
  $('trajeto-mostrar').checked = c.trajeto_no_recibo !== false;

  const texto = avisoDoTrajeto(r, m.inteiro);
  aviso.textContent = texto;
  aviso.hidden = !texto;

  const forma = Trajeto.paraSvg(Trajeto.decodificar(m.inteiro ? r.traco : r.exibido), { largura: 320, altura: 180 });
  quadro.hidden = !forma;
  if (forma) {
    $('trajeto-linha').setAttribute('d', forma.d);
    $('trajeto-saida').setAttribute('cx', forma.inicio[0]);
    $('trajeto-saida').setAttribute('cy', forma.inicio[1]);
    $('trajeto-chegada').setAttribute('x', forma.fim[0] - 5);
    $('trajeto-chegada').setAttribute('y', forma.fim[1] - 5);
  }

  numeros.textContent = '';
  for (const [rotulo, valor, marca] of linhasDoTrajeto(r.resumo)) {
    const dt = document.createElement('dt'), dd = document.createElement('dd');
    dt.textContent = rotulo;
    dd.textContent = valor;
    if (marca === 'google') {
      // Credito exigido pelo Google quando o dado da rota aparece sem um mapa
      // dele: o nome "Google Maps", sem traducao.
      const credito = document.createElement('span');
      credito.setAttribute('translate', 'no');
      credito.textContent = 'Google Maps';
      dd.append(' · ', credito);
    }
    numeros.append(dt, dd);
  }

  const botao = $('btn-trajeto-inteiro');
  botao.hidden = r.resumo.pontos.traco < 2;
  botao.textContent = m.inteiro ? 'Ver como sai no recibo' : 'Ver o traço inteiro';
  botao.setAttribute('aria-pressed', m.inteiro ? 'true' : 'false');
  $('btn-trajeto-enviar').hidden = false;
}

// Texto para ele mandar a quem esta testando: so numeros, nenhuma coordenada.
function textoDoDiagnosticoDoTrajeto() {
  const uma = ({ resumo: s }) => {
    const quando = agoraLocal(new Date(s.inicio));
    const cabeca = `${quando.data.split('-').reverse().slice(0, 2).join('/')} ${quando.hora} · ${s.plataforma || '?'} · ${Math.max(1, Math.round(s.duracaoS / 60))} min`;
    return [cabeca, ...linhasDoTrajeto(s).map(([rotulo, valor]) => `  ${rotulo}: ${valor}`)].join('\n');
  };
  const lista = Guardado.get('trajeto_historico') || [];
  const erros = (Guardado.get('erros_recentes') || []).map((x) => {
    const quando = agoraLocal(new Date(x.t));
    return `  ${quando.data.split('-').reverse().slice(0, 2).join('/')} ${quando.hora} · ${x.onde}${x.vezes ? ` (${x.vezes}x)` : ''} · ${x.msg}`;
  });
  const mapas = (Guardado.get('mapa_pedidos') || []).filter((x) => x && typeof x.r === 'string').map((x) => {
    const quando = agoraLocal(new Date(x.t));
    return `  ${quando.data.split('-').reverse().slice(0, 2).join('/')} ${quando.hora} · recibo …${x.rid} · ${x.r}`;
  });
  return ['Recibo Táxi · trajeto pelo GPS (teste interno)', ...lista.slice(0, 10).map(uma),
    ...(mapas.length ? [['Mapa de ruas, últimos pedidos:', ...mapas].join('\n')] : []),
    ...(erros.length ? [['Erros recentes do app:', ...erros].join('\n')] : [])].join('\n\n');
}

// Marcada de saida (maquete aprovada em 01/12/2026). Desmarcada, o recibo sai
// sem o trajeto e o caminho nao sai do aparelho.
$('trajeto-mostrar').addEventListener('change', () => {
  const c = corridaAtual();
  if (!c) return;
  c.trajeto_no_recibo = $('trajeto-mostrar').checked;
  guardarCorrida(c);
});

$('btn-trajeto-inteiro').addEventListener('click', () => {
  const m = memoriaDoTrajeto();
  m.inteiro = !m.inteiro;
  desenharTrajeto(corridaAtual());
});

$('btn-trajeto-enviar').addEventListener('click', async () => {
  const texto = textoDoDiagnosticoDoTrajeto();
  const { Share } = P();
  try {
    if (Share) await Share.share({ title: 'Trajeto pelo GPS (teste interno)', text: texto });
    else await navigator.clipboard.writeText(texto);
  } catch { /* fechou a folha de compartilhar: nada a fazer */ }
});

// A corrida apagada leva o traco junto: nem pontos, nem resultado, nem o log
// do plugin. O historico de numeros (sem coordenadas) fica.
function descartarTrajeto() {
  if (!trajetoLigado()) return;
  const m = memoriaDoTrajeto();
  m.ultimo = null; m.inteiro = false; m.tentados = {};
  gravador().descartar().catch(() => {});
}

// Ao abrir o app e ao voltar para a frente. O sistema pode ter fechado o app
// com a corrida andando (a gravacao morre junto): retoma, e o intervalo
// aparece como buraco. Sem corrida, nao pode sobrar traco guardado.
async function aoVoltarComTrajeto() {
  if (!trajetoLigado()) return;
  const c = corridaAtual();
  const g = gravador();
  if (!c) {
    if (Guardado.get('trajeto') || Guardado.get('trajeto_final')) await g.descartar().catch(() => {});
    return;
  }
  if (c.fim) return;
  if (g.conferirLimite()) return;       // parada de seguranca: quem avisa a tela e o aoPararSozinho
  if (g.gravando() !== c.inicio) await gravarTrajeto({ retomada: true, pedir: false });
}
if (P().App) P().App.addListener('resume', () => { aoVoltarComTrajeto(); });
// O banco do aparelho e conferido a cada volta do segundo plano (ver abrirBanco).
if (P().App) P().App.addListener('resume', () => { conferirBanco(); });
setTimeout(aoVoltarComTrajeto, 0);

// ── Taxímetro do app ───────────────────────────────────────────────────────
//
// Pedido do Anderson (03/12/2026): uma chave na tela da corrida liga ou
// desliga o taximetro, e o valor e calculado pela bandeira e pelo tempo, como
// nos apps de corrida. A conta (Trajeto.taximetro) roda sobre o caminho que o
// GPS grava em segundo plano, com a tarifa que o motorista digitou: por isso
// so existe com a flag do trajeto ligada.
//
// NAO e taximetro aferido (Portaria Inmetro 124/2022: so o instrumento ligado
// ao carro vale como taximetro). A tela diz isso, o valor entra no campo
// "Quanto cobrou?" para o motorista conferir, e o recibo leva o que ele
// confirmar. Desligado, o fim da corrida e o de sempre: ele digita o valor.
//
// A chave lembra a ultima escolha (Guardado 'taximetro'); a corrida guarda a
// dela (c.taximetro), que pode mudar no meio do caminho: o trajeto e gravado
// de qualquer jeito, entao ligar depois conta desde a saida.
function taximetroDaCorrida(c) {
  if (!trajetoLigado() || !tarifa()) return false;
  return c ? c.taximetro === true : Guardado.get('taximetro') === true;
}

function definirTaximetro(ligado) {
  Guardado.set('taximetro', !!ligado);
  const c = corridaAtual();
  if (c && !c.fim) { c.taximetro = !!ligado; guardarCorrida(c); }
  vibrar('LIGHT');
  desenharTaximetro();
}

$('taximetro-chave').addEventListener('click', () => {
  const c = corridaAtual();
  const ligar = !taximetroDaCorrida(c && !c.fim ? c : null);
  // Sem tarifa nao ha conta: digita primeiro, e a chave liga ao salvar.
  if (ligar && !tarifa()) { abrirTarifa({ depoisLigarTaximetro: true }); return; }
  definirTaximetro(ligar);
});

function desenharTaximetro() {
  const caixa = $('taximetro');
  if (!trajetoLigado()) { caixa.hidden = true; return; }
  caixa.hidden = false;
  const c = corridaAtual();
  const andando = !!c && !c.fim;
  const ligado = taximetroDaCorrida(andando ? c : null);
  $('taximetro-chave').setAttribute('aria-checked', String(ligado));
  $('taximetro-visor').hidden = !(ligado && andando);
  if (ligado && andando) atualizarTaximetro();
}

// O valor em dinheiro, com as casas da moeda do motorista.
function centavosDoTaximetro(valor) {
  const m = moedaDoCaixa();
  return Caixa.centavosDe(Math.max(0, Number(valor) || 0).toFixed(m.casas + 2), m.casas) || 0;
}
function dinheiroDoTaximetro(valor) { return dinheiro(centavosDoTaximetro(valor), moedaDoCaixa()); }
// O mesmo valor do jeito que o motorista digitaria no campo ("26,60").
function valorDoTaximetroNoCampo(valor) {
  const casas = moedaDoCaixa().casas;
  return (centavosDoTaximetro(valor) / 10 ** casas).toFixed(casas).replace('.', ',');
}

// O valor que corre na tela, com a corrida andando. Le os pontos que o GPS
// gravou ate agora (o que chegou com o Waze na frente vem do log do plugin) e
// refaz a conta. De 5 em 5 s com a tela da corrida aberta; fora dela, nada.
let lendoTaximetro = false;
async function atualizarTaximetro() {
  const c = corridaAtual();
  if (lendoTaximetro || !c || c.fim || !taximetroDaCorrida(c) || $('tela-corrida').hidden || document.hidden) return;
  lendoTaximetro = true;
  try {
    const g = gravador();
    const inicio = new Date(c.inicio).getTime();
    const gravando = g.gravando() === c.inicio;
    const brutos = gravando || g.temGravacao(c.inicio) ? await g.parcial(c.inicio) : [];
    const atual = corridaAtual();
    if (!atual || atual.inicio !== c.inicio || atual.fim || !taximetroDaCorrida(atual)) return;
    const agora = Date.now();
    const { pontos } = Trajeto.filtrar(brutos, { inicio, fim: agora });
    const conta = Trajeto.taximetro(pontos, { inicio, fim: agora, tarifa: tarifa(), bandeira: atual.bandeira || 1 });
    if (!conta) return;
    $('taximetro-valor').textContent = dinheiroDoTaximetro(conta.valor);
    const partes = [`${kmBR(conta.km)} km`, `${Math.max(1, Math.round((agora - inicio) / 60000))} min`];
    if (conta.segundosParado >= 60 && conta.valorTempo > 0) partes.push(`${Math.round(conta.segundosParado / 60)} min parado`);
    partes.push(`bandeira ${conta.bandeira}`);
    // Sem gravacao (permissao negada, GPS desligado), o valor so soma tempo: avisa.
    const m = memoriaDoTrajeto();
    const semGps = !gravando && !m.ligando
      ? ` O GPS não está gravando${m.ultimo && m.ultimo.corrida === c.inicio && !m.ultimo.ok ? ` (${motivoDoTrajeto(m.ultimo.motivo)})` : ''}: o valor não conta o caminho.` : '';
    $('taximetro-detalhe').textContent = `${partes.join(' · ')}.${semGps}`;
  } catch { /* fica o ultimo valor na tela */ } finally {
    lendoTaximetro = false;
  }
}
setInterval(atualizarTaximetro, 5000);
if (P().App) P().App.addListener('resume', () => { atualizarTaximetro(); });

// Encerrou com o taximetro ligado: o valor calculado entra no "Quanto
// cobrou?", se o campo esta vazio ou ainda com o valor que o proprio taximetro
// pos (o que o motorista digitou nunca e trocado). Sem caminho gravado, nao
// sugere nada: so o tempo nao e a corrida.
function aplicarTaximetro(c) {
  const r = resultadoDoTrajeto(c);
  if (!c || !c.taximetro || !r || !r.taximetro || r.resumo.pontos.filtrados < 2) return;
  const texto = valorDoTaximetroNoCampo(r.taximetro.valor);
  if (!c.valor_cobrado || c.valor_cobrado === c.valor_do_taximetro) c.valor_cobrado = texto;
  c.valor_do_taximetro = texto;
  guardarCorrida(c);
}

// A linha embaixo do "Quanto cobrou?": de onde saiu o valor.
function linhaDoTaximetro(c) {
  if (!trajetoLigado() || !c || !c.fim || !c.taximetro) return '';
  const r = resultadoDoTrajeto(c);
  if (!r) return memoriaDoTrajeto().fechando === c.inicio ? 'Calculando o valor pelo taxímetro do app…' : '';
  const x = r.taximetro;
  if (!x || r.resumo.pontos.filtrados < 2) {
    return 'O GPS não gravou o caminho desta corrida, e o taxímetro do app não calculou. Digite o valor.';
  }
  const partes = [`bandeirada ${dinheiroDoTaximetro(x.bandeirada)}`, `${kmBR(x.kmCobrado)} km ${dinheiroDoTaximetro(x.valorKm)}`];
  if (x.segundosParado >= 30 && x.valorTempo > 0) {
    partes.push(`${Math.max(1, Math.round(x.segundosParado / 60))} min parado ${dinheiroDoTaximetro(x.valorTempo)}`);
  }
  return `Taxímetro do app, bandeira ${x.bandeira}: ${partes.join(' + ')} = ${dinheiroDoTaximetro(x.valor)}. Confira antes de cobrar.`;
}

// ── Localização ────────────────────────────────────────────────────────────
//
// So com o app aberto, e so quando o motorista abre a corrida ou toca no alvo:
// nada em segundo plano. A posicao serve para a origem do recibo e para a
// estimativa, e nao e guardada em lugar nenhum fora do aparelho. (O prototipo
// do trajeto, acima, e a excecao, e so existe com a flag ligada.)

// Rua e numero primeiro: e o que a empresa do passageiro espera ler no recibo.
function enderecoLegivel(a) {
  const rua = [a.thoroughfare, a.subThoroughfare].filter(Boolean).join(', ');
  // Rua sem bairro (rodovia, estrada): vai a cidade, senao o recibo diz so
  // "BR277" (o primeiro recibo de verdade com a chegada pelo GPS, em 04/12/2026).
  const bairro = a.subLocality || a.locality || '';
  const texto = rua
    ? (bairro ? `${rua} - ${bairro}` : rua)
    : ((a.areasOfInterest || [])[0] || bairro || '');
  return texto.slice(0, 200);
}

let localizando = null;

// Nunca trava a tela: sem permissao, sem sinal de GPS ou no navegador, a
// origem fica para digitar. `forcar` e o toque no alvo: troca ate o que o
// motorista digitou, e explica quando nao deu.
function localizar({ forcar = false } = {}) {
  if (!localizando) {
    localizando = buscarPosicao(forcar).finally(() => {
      localizando = null;
      $('btn-localizar').disabled = false;
    });
  }
  return localizando;
}

async function buscarPosicao(forcar) {
  const { Geolocation, NativeGeocoder } = P();
  if (!Geolocation) return;
  const avisar = (texto) => {
    if (!forcar) return;
    $('dica-origem').textContent = texto;
    $('dica-origem').hidden = false;
  };
  $('btn-localizar').disabled = true;
  try {
    let perm = await Geolocation.checkPermissions();
    if (['prompt', 'prompt-with-rationale'].includes(perm.location)) {
      perm = await Geolocation.requestPermissions({ permissions: ['location'] });
    }
    // Aproximada tambem serve: a origem sai menos precisa, e ele confere.
    if (perm.location !== 'granted' && perm.coarseLocation !== 'granted') {
      avisar('Sem permissão de localização. Libere nos Ajustes do aparelho ou digite a origem.');
      return;
    }
    const pos = await Geolocation.getCurrentPosition({
      enableHighAccuracy: true, timeout: 10000, maximumAge: 30000,
    });
    posicao = { lat: pos.coords.latitude, lng: pos.coords.longitude };
    $('dica-origem').hidden = true;
  } catch {
    avisar('Não consegui sua localização agora. Digite a origem.');
    return;
  }

  // Daqui em diante a posicao ja existe e serve para a estimativa mesmo que
  // o nome da rua nao venha: no iPhone o geocodificador precisa de internet,
  // e a falha dele era tratada como falha do GPS — a posicao ficava fora da
  // corrida guardada e a mensagem dizia que nao havia localizacao.
  let a = null;
  if (NativeGeocoder) {
    try {
      const { addresses } = await NativeGeocoder.reverseGeocode({
        latitude: posicao.lat, longitude: posicao.lng, useLocale: true, maxResults: 1,
      });
      a = (addresses || [])[0] || null;
    } catch { /* sem nome de rua; a posicao basta */ }
  }
  if (a) {
    cidadeAtual = a.locality || a.subAdministrativeArea || '';
    const texto = enderecoLegivel(a);
    const campo = $('corrida-origem');
    // Nao passa por cima do que o motorista digitou, a nao ser que ele peca.
    if (texto && (forcar || !campo.value.trim() || origemDoGps)) {
      campo.value = texto;
      origemDoGps = true;
    }
  } else {
    avisar('Peguei sua posição, mas não o nome da rua. Digite a origem, se quiser que ela saia no recibo.');
  }
  aoEditarCorrida();
}

$('btn-localizar').addEventListener('click', () => { vibrar('LIGHT'); localizar({ forcar: true }); });

// ── Estimativa ─────────────────────────────────────────────────────────────
//
// O servidor devolve so a rota (km e minutos, com e sem transito). A faixa de
// preco e calculada aqui, com a tarifa que o motorista digitou: cada cidade
// tem a sua, e nenhuma tabela nossa ficaria em dia com todas.
const tarifa = () => Guardado.get('tarifa');

// A posicao do GPS enquanto a origem na tela for a que veio dele; senao, o
// que o motorista digitou.
function origemParaEstimar() {
  const texto = $('corrida-origem').value.trim();
  if (posicao && (origemDoGps || !texto)) return { lat: posicao.lat, lng: posicao.lng };
  return texto.length >= 3 ? { origem: texto } : null;
}

// Distancia em linha reta, em km (haversine). Serve so para saber se o GPS
// ainda aponta para o mesmo lugar.
function distanciaKm(a, b) {
  const rad = (g) => (g * Math.PI) / 180;
  const dLat = rad(b.lat - a.lat), dLng = rad(b.lng - a.lng);
  const h = Math.sin(dLat / 2) ** 2
    + Math.cos(rad(a.lat)) * Math.cos(rad(b.lat)) * Math.sin(dLng / 2) ** 2;
  return 2 * 6371 * Math.asin(Math.sqrt(h));
}

// A estimativa vale enquanto for da mesma rota. Trocar o destino invalida
// sempre. A origem depende de como foi consultada: pelo GPS, vale enquanto o
// aparelho estiver no mesmo lugar (ate 150 m), mesmo que o motorista digite o
// nome da rua depois — ele esta so nomeando onde esta, e o recibo precisa do
// texto; por texto, vale enquanto o texto for o mesmo. Antes, qualquer mexida
// na origem descartava uma consulta certa, e contada no teto do dia.
function estimativaValida() {
  if (!rotaEstimada || rotaEstimada.destino !== $('corrida-destino').value.trim()) return false;
  if (rotaEstimada.posicao) return !!posicao && distanciaKm(posicao, rotaEstimada.posicao) < 0.15;
  return !origemDoGps && rotaEstimada.origem === $('corrida-origem').value.trim();
}

// Embaixo, a bandeirada e o km pela rota do Google. Em cima, o tempo que o
// transito acrescenta, cobrado como hora parada — abaixo de certa velocidade
// o taximetro cobra tempo em vez de km —, e 10% de folga, porque o caminho
// feito raramente e o que o Google sugeriu.
function faixaDoValor(rota, t, b) {
  const porKm = b === 2 ? t.km2 : t.km1;
  const base = t.bandeirada + rota.km * porKm;
  const parado = (Math.max(0, rota.minutos - rota.minutos_sem_transito) / 60) * t.hora;
  return { de: Math.floor(base), ate: Math.ceil((base + parado) * 1.1) };
}

const faixaDaCorrida = (c) => (c && c.estimativa && tarifa()
  ? faixaDoValor(c.estimativa, tarifa(), c.bandeira || 1) : null);

const emReaisInteiros = (n) => `${moedaAtual().simbolo} ${n.toLocaleString('pt-BR')}`;
const textoDaFaixa = (f) => (f.de >= f.ate
  ? emReaisInteiros(f.ate) : `${emReaisInteiros(f.de)} a ${emReaisInteiros(f.ate)}`);
const kmBR = (km) => km.toLocaleString('pt-BR', { maximumFractionDigits: 1 });

function desenharEstimativa() {
  [1, 2].forEach((b) => $(`bandeira-${b}`).setAttribute('aria-checked', String(b === bandeira)));
  const t = tarifa();
  $('btn-editar-tarifa').hidden = !t;
  const mostrarFaixa = !!t && estimativaValida();
  $('resultado-estimativa').hidden = !mostrarFaixa;
  if (!mostrarFaixa) return;
  $('estimativa-faixa').textContent = textoDaFaixa(faixaDoValor(rotaEstimada, t, bandeira));
  $('estimativa-rota').textContent =
    `${kmBR(rotaEstimada.km)} km · cerca de ${rotaEstimada.minutos} min com trânsito · bandeira ${bandeira}`;
}

function escolherBandeira(b) {
  bandeira = b;
  Guardado.set('bandeira', b);
  const c = corridaAtual();
  if (c) { c.bandeira = b; guardarCorrida(c); }
  vibrar('LIGHT');
  desenharEstimativa();
  atualizarTaximetro();   // o valor que corre na tela muda com a bandeira
}
$('bandeira-1').addEventListener('click', () => escolherBandeira(1));
$('bandeira-2').addEventListener('click', () => escolherBandeira(2));

const MOTIVOS_DA_ESTIMATIVA = {
  destino_invalido: 'Digite o destino para estimar.',
  origem_invalida: 'Digite a origem, ou toque no alvo ao lado dela para usar sua localização.',
  destino_nao_encontrado:
    'Não encontrei esse destino. Tente com rua e número, ou o nome de um lugar conhecido.',
  limite_diario: 'Você chegou ao limite de estimativas de hoje.',
  indisponivel_hoje: 'A estimativa atingiu o limite de hoje para todos os motoristas. Volta amanhã.',
  falha_na_consulta: 'O serviço de rotas não respondeu. Tente de novo em instantes.',
  // Vale para a estimativa sem chave no servidor e para o login fora do ar
  // (503 de /api/* e o 503 que o api() inventa quando nao da para renovar).
  indisponivel: 'A estimativa não está disponível agora. Tente de novo em instantes.',
  nao_autenticado: 'Sua sessão expirou. Entre de novo.',
};

function avisoDaEstimativa(texto) {
  $('aviso-estimativa').textContent = texto;
  $('aviso-estimativa').hidden = !texto;
}

let estimando = false;   // um pedido por vez: toque repetido nao gera outra consulta

async function estimar() {
  if (estimando) return;
  avisoDaEstimativa('');
  const destino = $('corrida-destino').value.trim();
  if (destino.length < 3) {
    avisoDaEstimativa(MOTIVOS_DA_ESTIMATIVA.destino_invalido);
    $('corrida-destino').focus();
    return;
  }
  // A tarifa vem antes de gastar uma consulta: sem ela nao ha faixa a mostrar.
  if (!tarifa()) { abrirTarifa({ depoisEstimar: true }); return; }

  // O botao trava ANTES de esperar o GPS: a espera leva ate 10 s, e cada toque
  // nela era mais um pedido ao Google, contado no teto e na conta.
  const botao = $('btn-estimar');
  estimando = true;
  botao.disabled = true;
  botao.textContent = 'Estimando…';
  try {
    if (!origemParaEstimar() && localizando) {
      // Com teto: uma promessa de permissao que nunca resolve nao pode
      // prender o botao para sempre.
      await Promise.race([localizando, new Promise((ok) => setTimeout(ok, 12000))]);
    }
    const origem = origemParaEstimar();
    if (!origem) { avisoDaEstimativa(MOTIVOS_DA_ESTIMATIVA.origem_invalida); return; }

    const resp = await api('/api/estimativa', {
      method: 'POST',
      body: JSON.stringify({ ...origem, destino, cidade: cidadeAtual }),
    });
    const corpo = await resp.json().catch(() => ({}));
    if (resp.status === 401) {
      // O api() ja tentou renovar: sessao morta de verdade. Sair aqui leva ao
      // login; a corrida aberta sobrevive e volta quando ele entrar.
      encerrarSessao();
      return;
    }
    if (!resp.ok || typeof corpo.km !== 'number') {
      avisoDaEstimativa(MOTIVOS_DA_ESTIMATIVA[corpo.erro] || 'Não foi possível estimar agora.');
      return;
    }
    rotaEstimada = {
      km: corpo.km,
      minutos: corpo.minutos,
      minutos_sem_transito: corpo.minutos_sem_transito,
      destino,
      // Como a origem foi consultada: e isso que decide ate quando vale.
      ...('lat' in origem ? { posicao: { lat: origem.lat, lng: origem.lng } } : { origem: origem.origem }),
    };
    aoEditarCorrida();      // guarda na corrida aberta e desenha a faixa
    vibrar('LIGHT');
  } catch {
    avisoDaEstimativa('Sem conexão. A estimativa precisa de internet; a corrida e o recibo funcionam sem.');
  } finally {
    estimando = false;
    botao.disabled = false;
    botao.textContent = 'Estimar valor';
  }
}
$('btn-estimar').addEventListener('click', estimar);

// ── Tarifa da cidade ───────────────────────────────────────────────────────
let estimarDepoisDaTarifa = false;
let taximetroDepoisDaTarifa = false;   // a chave do taximetro foi tocada sem tarifa: liga ao salvar

// Reais digitados do jeito brasileiro: "4,50", "R$ 4,50" ou "4.50".
function numeroDe(texto) {
  // Espaco so nas pontas e depois do "R$": "4 50" nao e 450, e recusado.
  let s = String(texto || '').trim().replace(/^R\$\s*/i, '');
  if (/\s/.test(s)) return null;
  if (s.includes(',')) s = s.replace(/\./g, '').replace(',', '.');
  if (!/^\d+(\.\d+)?$/.test(s)) return null;
  const n = Number(s);
  return Number.isFinite(n) && n < 10000 ? n : null;
}
const numeroBR = (n) => (n == null ? '' : n.toFixed(2).replace('.', ','));

function abrirTarifa({ depoisEstimar = false, depoisLigarTaximetro = false } = {}) {
  estimarDepoisDaTarifa = depoisEstimar;
  taximetroDepoisDaTarifa = depoisLigarTaximetro;
  const t = tarifa() || {};
  $('t-bandeirada').value = numeroBR(t.bandeirada);
  $('t-hora').value = numeroBR(t.hora);
  $('t-km1').value = numeroBR(t.km1);
  $('t-km2').value = numeroBR(t.km2);
  $('erro-tarifa').hidden = true;
  mostrar('tela-tarifa');
}

$('btn-tarifa').addEventListener('click', () => abrirTarifa());
$('btn-editar-tarifa').addEventListener('click', () => abrirTarifa());
$('btn-fechar-tarifa').addEventListener('click', () => {
  estimarDepoisDaTarifa = false;
  taximetroDepoisDaTarifa = false;
  voltarParaBase();
});

$('form-tarifa').addEventListener('submit', (ev) => {
  ev.preventDefault();
  const t = {
    bandeirada: numeroDe($('t-bandeirada').value),
    km1: numeroDe($('t-km1').value),
    km2: numeroDe($('t-km2').value),
    hora: numeroDe($('t-hora').value),
  };
  if (Object.values(t).some((v) => v == null) || !t.km1 || !t.km2) {
    $('erro-tarifa').textContent =
      'Preencha os quatro valores em reais, com vírgula nos centavos. O km não pode ser zero.';
    $('erro-tarifa').hidden = false;
    return;
  }
  Guardado.set('tarifa', t);
  vibrar('LIGHT');
  const estimarAgora = estimarDepoisDaTarifa;
  estimarDepoisDaTarifa = false;
  const ligarTaximetro = taximetroDepoisDaTarifa;
  taximetroDepoisDaTarifa = false;
  voltarParaBase();
  if (ligarTaximetro) definirTaximetro(true);
  else if (!$('tela-corrida').hidden) desenharTaximetro();   // tarifa nova: o valor na tela muda
  // Veio do botao de estimar: segue para a estimativa, sem pedir outro toque.
  if (estimarAgora && !$('tela-corrida').hidden) estimar();
});

// ── Início ─────────────────────────────────────────────────────────────────
// toISOString devolve UTC; para a hora do relógio do motorista, monta local.
function agoraLocal(d = new Date()) {
  const p = (n) => String(n).padStart(2, '0');
  return {
    data: `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`,
    hora: `${p(d.getHours())}:${p(d.getMinutes())}`,
  };
}

function preencherDataEHora() {
  const agora = agoraLocal();
  $('data').value = agora.data;
  $('hora').value = agora.hora;
}

async function iniciar() {
  preencherDataEHora();
  atualizarCabecalho();
  aplicarMoedaNaTela();   // com o que ficou guardado; a sessao atualiza se houver rede
  if (!token()) { mostrar('tela-login'); return; }
  const inicioDesde = performance.now();   // a tela cheia da abertura so cobre quem ainda nao tocou em nada
  irParaInicio();
  retomarDepoisDeRecarregar();
  // Antes de qualquer envio: recibos de antes desta versao ganham o dono, com
  // ou sem sinal, para a fila deste motorista nao se misturar com a de outro.
  // Se o banco local falhar, o app segue (a corrida ja vive sem ele).
  try { await marcarDonoDosRecibos(); } catch { /* fica para a proxima */ }
  try { await marcarDonoDosLancamentos(); } catch { /* fica para a proxima */ }
  // Os recibos que o caixa ainda nao tem (na primeira abertura da 1.8, todos)
  // viram receitas antes de pedir a sessao: com sinal fraco ela demora (o
  // pedido nao tem prazo), e o cartao dizia "Nenhum lançamento hoje" enquanto
  // o Caixa, aberto por ele, ja mostrava a receita. A receita leva o dono do
  // recibo, marcado logo acima; a sessao so troca e-mail por id depois.
  try { if (await completarCaixaComRecibos()) desenharCaixaDoInicio(); } catch { /* fica para a proxima abertura */ }
  await atualizarSessao();
  // O nome da saudacao e o dono da corrida aberta chegam com a sessao.
  if (!$('tela-inicio').hidden) irParaInicio();
  // De novo com a sessao: o recibo antigo sem dono, que so ganha o dono quando
  // o id chega com ela, tambem entra. O que ja entrou fica como esta.
  try { if (await completarCaixaComRecibos()) desenharCaixaDoInicio(); } catch { /* fica para a proxima abertura */ }
  await iniciarCompras();
  carregarLojaParaVitrine();   // precos da vitrine e "ja assina?", sem esperar
  abrirVitrineAoAbrir(inicioDesde);   // no Gratis, os planos cobrem a tela uma vez por abertura
  await atualizarSugestoesDeLocal();
  await atualizarAvisoFila();
  apagarMapasSemRecibo().catch(() => {});   // mapa de recibo que saiu do aparelho nao fica guardado
  sincronizar().then(atualizarAvisoFila);
}

iniciar();
