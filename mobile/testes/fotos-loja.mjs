// Capturas para a ficha das lojas, a partir do app de verdade (www/ + a sonda
// dos testes), no Chrome sem janela.
//
//   node mobile/testes/fotos-loja.mjs <pasta de saída>
//
// Saem cinco telas (inicio com o caixa, fazer corrida com a estimativa, recibo
// com QR, caixa do dia e assinatura), cada uma no tamanho de cada loja:
//   ios-*.png   1320 x 2868 (iPhone 6,9"), com o espaco da barra de status
//   play-*.png  1080 x 1920
//
// Os precos sao os que a sonda poe na mao (cenario c=pro). Preco novo? Trocar
// la e rodar de novo: imagem de loja com preco velho ja ficou no ar por semanas
// (19,90 ate 01/12/2026). As trocas de texto abaixo so tiram da tela os dados
// de teste da sonda ("Olá, Teste", recibo ainda na fila, hora da rodada).
//
// A do iPhone sai SEM a barra de status (hora, sinal, bateria): o Chrome nao
// tem. Antes de enviar a App Store, a faixa de cima (186 px) e colada de uma
// captura do simulador, para as cinco ficarem iguais.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

// fileURLToPath, e nao .pathname: o caminho do projeto tem espaco ("Recibo Taxi").
const MOBILE = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const [SAIDA = path.join(process.cwd(), 'fotos-loja')] = process.argv.slice(2);
const WWW = path.join(MOBILE, 'www');
const CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const espera = (ms) => new Promise((ok) => setTimeout(ok, ms));
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'recibo-loja-'));
const web = path.join(tmp, 'web');
fs.cpSync(WWW, web, { recursive: true });
const pagina = path.join(web, 'index.html');
const ancora = '<script src="config.js"></script>';
const html = fs.readFileSync(pagina, 'utf8');
const sonda = fs.readFileSync(path.join(MOBILE, 'testes', 'sonda-corrida.html'), 'utf8');
fs.writeFileSync(pagina, html.replace(ancora, () => sonda + ancora));
const TIPOS = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css', '.png': 'image/png', '.jpg': 'image/jpeg', '.json': 'application/json', '.svg': 'image/svg+xml' };
const servidor = http.createServer((req, res) => {
  const arquivo = path.join(web, decodeURIComponent(new URL(req.url, 'http://x').pathname));
  if (!arquivo.startsWith(web) || !fs.existsSync(arquivo) || fs.statSync(arquivo).isDirectory()) { res.writeHead(404); res.end(); return; }
  res.writeHead(200, { 'Content-Type': TIPOS[path.extname(arquivo)] || 'application/octet-stream' });
  fs.createReadStream(arquivo).pipe(res);
});
await new Promise((ok) => servidor.listen(0, '127.0.0.1', ok));
const BASE = `http://127.0.0.1:${servidor.address().port}/index.html`;
const perfil = path.join(tmp, 'perfil');
const chrome = spawn(CHROME, ['--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check', '--use-mock-keychain', '--password-store=basic', '--disable-extensions', `--user-data-dir=${perfil}`, '--remote-debugging-port=0', 'about:blank'], { stdio: 'ignore' });
async function encerrar(codigo) {
  const saiu = new Promise((ok) => { chrome.once('exit', ok); setTimeout(ok, 3000); });
  try { chrome.kill('SIGKILL'); } catch { /* já saiu */ }
  await saiu; servidor.close();
  try { fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 5, retryDelay: 300 }); } catch { /* temporário */ }
  process.exit(codigo);
}
setTimeout(() => { console.log('passou de 8 minutos'); encerrar(2); }, 480000).unref();
let alvo;
for (let i = 0; i < 80 && !alvo; i++) {
  await espera(250);
  try {
    const porta = fs.readFileSync(path.join(perfil, 'DevToolsActivePort'), 'utf8').split('\n')[0];
    alvo = (await (await fetch(`http://127.0.0.1:${porta}/json/list`)).json()).find((t) => t.type === 'page');
  } catch { /* subindo */ }
}
if (!alvo) { console.log('Chrome sem porta de depuração'); await encerrar(2); }
const ws = new WebSocket(alvo.webSocketDebuggerUrl);
await new Promise((ok, falha) => { ws.onopen = ok; ws.onerror = falha; });
let seq = 0; const esperando = new Map();
ws.onmessage = (m) => { const d = JSON.parse(m.data); if (d.id && esperando.has(d.id)) { esperando.get(d.id)(d); esperando.delete(d.id); } };
const cdp = (method, params = {}) => new Promise((ok) => { const n = ++seq; esperando.set(n, ok); ws.send(JSON.stringify({ id: n, method, params })); });
const avaliar = async (expr) => (await cdp('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true })).result?.result?.value;
await cdp('Page.enable'); await cdp('Runtime.enable');
fs.mkdirSync(SAIDA, { recursive: true });
// iPhone 6,9" = 440 x 956 pt @3 (1320 x 2868), com a área segura do aparelho (62 pt em cima, 34 embaixo).
// Play = 432 x 768 @2,5 (1080 x 1920), sem barra de status, como as capturas atuais.
// [cenário da sonda, nome, trocas de texto para a tela não sair com dados de teste]
const NOME = [['Olá, Teste', 'Olá, André'], ['Teste Navegador', 'André Ribeiro'], ['WEB1A23', 'ABC1D23']];
const CASOS = [
  ['c=caixa&passo=12', '1-inicio', NOME],
  ['passo=3', '2-fazer-corrida', NOME],
  ['passo=8', '3-recibo', [...NOME,
    ['Ainda não enviado. O passageiro já pode ler o QR: o recibo aparece para ele quando este celular tiver sinal, com o app aberto.', 'O recibo abre no navegador, sem instalar aplicativo.'],
    ['⏳ Aguardando sinal para sincronizar', '✓ Sincronizado']]],
  ['c=caixa&passo=1', '4-caixa', NOME],
  ['c=pro', '5-assinatura', NOME],
];
const TAMANHOS = [['ios', 440, 956, 3, 62, 34], ['play', 495, 880, 1080 / 495, 0, 0]];
for (const [loja, largura, altura, escala, topo, base] of TAMANHOS) {
  await cdp('Emulation.setDeviceMetricsOverride', { width: largura, height: altura, deviceScaleFactor: escala, mobile: true });
  for (const [hash, nome, trocas] of CASOS) {
    await cdp('Page.navigate', { url: 'about:blank' }); await espera(300);
    await cdp('Page.navigate', { url: `${BASE}#${hash}` });
    await espera(5000);
    if (topo) await avaliar(`(() => { const s = document.createElement('style'); s.textContent = '.barra{padding-top:calc(${topo}px + .9rem)!important} body{padding-bottom:${base}px!important}'; document.head.append(s); })()`);
    await avaliar("(() => { const b = document.getElementById('btn-perfil'); if (b) { b.hidden = false; document.getElementById('perfil-iniciais').textContent = 'AR'; } })()");
    await avaliar(`(() => { const trocas = ${JSON.stringify(trocas)}; const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT); let n; while ((n = w.nextNode())) { for (const [de, para] of trocas) if (n.nodeValue.includes(de)) n.nodeValue = n.nodeValue.replace(de, para); n.nodeValue = n.nodeValue.replace(/\\b\\d{2}:\\d{2} às \\d{2}:\\d{2}\\b/, '14:12 às 14:43'); } })()`);
    await avaliar('window.scrollTo(0, 0)'); await espera(400);
    const medidas = await avaliar('JSON.stringify({ pagina: document.documentElement.scrollHeight, iniciais: document.getElementById("perfil-iniciais")?.textContent, caixa: typeof CAIXA_A_PARTIR === "undefined" ? null : String(window.CAIXA_A_PARTIR) })');
    const foto = await cdp('Page.captureScreenshot', { format: 'png', clip: { x: 0, y: 0, width: largura, height: altura, scale: 1 } });
    fs.writeFileSync(path.join(SAIDA, `${loja}-${nome}.png`), Buffer.from(foto.result.data, 'base64'));
    console.log('foto', loja, nome, medidas);
  }
}
await encerrar(0);
