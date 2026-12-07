/* Gerador de PDF mínimo, só o que um recibo precisa.
 *
 * Por que à mão em vez de jsPDF: o app tem que funcionar offline, então a
 * biblioteca teria de vir empacotada — são ~300 KB para desenhar dez linhas
 * de texto. PDF 1.4 com uma página e fonte padrão cabe em 120 linhas.
 *
 * Helvetica usa WinAnsiEncoding, que cobre o português (á, ç, ã, õ).
 */

// Acima do Latin-1 o WinAnsi ainda tem alguns caracteres: o €, de quem cobra em
// euro, e a pontuacao que o teclado do iPhone troca sozinho (’ “ ” –).
const WIN_ANSI_EXTRA = {
  '€': '\x80', '‚': '\x82', 'ƒ': '\x83', '„': '\x84', '…': '\x85', '†': '\x86', '‡': '\x87',
  'ˆ': '\x88', '‰': '\x89', 'Š': '\x8a', '‹': '\x8b', 'Œ': '\x8c', 'Ž': '\x8e', '‘': '\x91',
  '’': '\x92', '“': '\x93', '”': '\x94', '•': '\x95', '–': '\x96', '—': '\x97', '˜': '\x98',
  '™': '\x99', 'š': '\x9a', '›': '\x9b', 'œ': '\x9c', 'ž': '\x9e', 'Ÿ': '\x9f',
};

const temWinAnsi = (ch) => ch.codePointAt(0) <= 0xff || ch in WIN_ANSI_EXTRA;

function paraWinAnsi(texto) {
  // Fora do WinAnsi vira '?' — melhor um caractere trocado que um PDF quebrado.
  let saida = '';
  for (const ch of String(texto)) {
    saida += ch.codePointAt(0) <= 0xff ? ch : (WIN_ANSI_EXTRA[ch] || '?');
  }
  return saida;
}

function escaparPdf(texto) {
  return paraWinAnsi(texto).replace(/\\/g, '\\\\').replace(/\(/g, '\\(').replace(/\)/g, '\\)');
}

function bytesLatin1(str) {
  const out = new Uint8Array(str.length);
  for (let i = 0; i < str.length; i++) out[i] = str.charCodeAt(i) & 0xff;
  return out;
}

// Largura do texto na Helvetica, em pontos, por classe de caractere (em
// milesimos de em, arredondados para cima a partir da tabela da fonte):
// maiusculas e largos ~0,72, minusculas ~0,56, digitos 0,56, estreitos
// (i l j t f . , : ; ' | ! espaco) ~0,30. Era uma media unica de 0,56 e um
// endereco em CAIXA ALTA (habito comum) passava da margem direita.
const LARGURA_UTIL = 483;   // entre as margens (56 a 539)
function larguraDe(texto, tam) {
  let em = 0;
  for (const ch of String(texto)) {
    if (/[ijlt f.,:;'|!]/.test(ch) || ch === ' ') em += 0.30;
    else if (/[A-ZÀ-ÖØ-Þ@%&]/.test(ch) || ch === 'm' || ch === 'w' || ch === 'W' || ch === 'M') em += 0.72;
    else em += 0.56;
  }
  return em * tam;
}
const cabeNaLinha = (texto, tam, largura = LARGURA_UTIL) => larguraDe(texto, tam) <= largura;

/** Quebra em linhas por palavra; com `maximo` linhas, a ultima leva "…".
 * `largura` e a da coluna, em pontos; sem ela, a da pagina entre as margens. */
function quebrarLinhas(texto, tam, maximo = Infinity, largura = LARGURA_UTIL) {
  const palavras = String(texto || '').split(/\s+/).filter(Boolean);
  const linhas = [];
  let atual = '';
  // Palavra maior que a linha (um link sem espacos): parte onde couber.
  const partir = (palavra) => {
    const pedacos = [];
    let pedaco = '';
    for (const ch of palavra) {
      if (pedaco && !cabeNaLinha(pedaco + ch, tam, largura)) { pedacos.push(pedaco); pedaco = ''; }
      pedaco += ch;
    }
    if (pedaco) pedacos.push(pedaco);
    return pedacos;
  };
  for (const palavra of palavras) {
    for (const pedaco of (cabeNaLinha(palavra, tam, largura) ? [palavra] : partir(palavra))) {
      const tentativa = atual ? `${atual} ${pedaco}` : pedaco;
      if (cabeNaLinha(tentativa, tam, largura)) { atual = tentativa; continue; }
      if (atual) linhas.push(atual);
      atual = pedaco;
    }
  }
  if (atual) linhas.push(atual);
  if (linhas.length > maximo) {
    let ultima = linhas[maximo - 1];
    linhas.length = maximo;
    while (ultima && !cabeNaLinha(ultima + '…', tam, largura)) ultima = ultima.slice(0, -1);
    linhas[maximo - 1] = ultima.replace(/\s+$/, '') + '…';
  }
  return linhas.length ? linhas : [''];
}

/** Duracao da corrida, "35 min" ou "1 h 05 min"; '' sem as duas horas.
 *
 * A mesma conta do servidor (duracao_da_corrida, na pagina do recibo):
 * chegada antes da saida e corrida que virou a meia-noite, e horas iguais nao
 * dizem quanto durou, entao nao sai nada em vez de "0 min". */
function duracaoDaCorrida(d) {
  const ler = (h) => {
    const m = /^([01]\d|2[0-3]):([0-5]\d)$/.exec(String(h || ''));
    return m ? Number(m[1]) * 60 + Number(m[2]) : null;
  };
  const saida = ler(d && d.hora), chegada = ler(d && d.hora_fim);
  if (saida === null || chegada === null) return '';
  let minutos = chegada - saida;
  if (minutos < 0) minutos += 24 * 60;
  if (!minutos) return '';
  const horas = Math.floor(minutos / 60), resto = minutos % 60;
  if (!horas) return `${resto} min`;
  return resto ? `${horas} h ${String(resto).padStart(2, '0')} min` : `${horas} h`;
}

/** Le o cabecalho de um JPEG em base64: { largura, altura, canais } ou null.
 *
 * O PDF embute o JPEG como esta (DCTDecode) e precisa declarar o tamanho e o
 * espaco de cor CERTOS: com o numero errado a imagem some sem erro nenhum. O
 * logo do motorista vem do servidor ja em RGB, mas o que manda aqui e o
 * arquivo que esta no aparelho, nao o que alguem disse sobre ele. */
function dimensoesDoJpeg(base64) {
  let bin;
  try { bin = atob(String(base64 || '')); } catch { return null; }
  if (bin.length < 4 || bin.charCodeAt(0) !== 0xff || bin.charCodeAt(1) !== 0xd8) return null;
  let i = 2;
  while (i + 9 < bin.length) {
    if (bin.charCodeAt(i) !== 0xff) return null;
    const marca = bin.charCodeAt(i + 1);
    if (marca === 0xff) { i++; continue; }                       // enchimento
    if (marca === 0xd8 || (marca >= 0xd0 && marca <= 0xd7) || marca === 0x01) { i += 2; continue; }
    const tamanho = bin.charCodeAt(i + 2) * 256 + bin.charCodeAt(i + 3);
    // SOF0..SOF15, menos DHT (C4), JPG (C8) e DAC (CC): e onde estao as medidas.
    if (marca >= 0xc0 && marca <= 0xcf && marca !== 0xc4 && marca !== 0xc8 && marca !== 0xcc) {
      return {
        altura: bin.charCodeAt(i + 5) * 256 + bin.charCodeAt(i + 6),
        largura: bin.charCodeAt(i + 7) * 256 + bin.charCodeAt(i + 8),
        canais: bin.charCodeAt(i + 9),
        bytes: bin,
      };
    }
    if (tamanho < 2) return null;
    i += 2 + tamanho;
  }
  return null;
}

/** Monta o PDF de um recibo e devolve base64.
 *
 * `qr` sao as linhas da matriz do QR ('1' = modulo escuro), que o app.js
 * monta a partir de `link`. Sem elas o PDF sai sem o QR.
 *
 * `logo` e o logotipo do motorista ({ base64 } de um JPEG), quando o recibo
 * saiu com ele e a imagem esta no aparelho; sem ele, ou se o arquivo nao for
 * um JPEG que o PDF saiba declarar, vai a marca do Recibo Taxi.
 *
 * Desenho (app 1.9, o mesmo da pagina do recibo): titulo e codigo, a imagem
 * no canto, valor e pagamento, a corrida em linha do tempo (saida e chegada,
 * cada uma com a sua hora), distancia e duracao, passageiro, motorista, QR e
 * as linhas legais.
 *
 * Com `dados.trajeto` (o caminho que o GPS gravou, sem as pontas), o desenho
 * dele vai ao lado da linha do tempo, em vetor: nao depende de internet nem
 * de imagem de mapa. Precisa do trajeto.js carregado; sem ele, sai sem.
 *
 * `mapa` e o mapa de ruas desse trajeto ({ base64 } de um JPEG), quando o app
 * ja o buscou no servidor: entra no lugar do vetor, largo se a pagina tem
 * espaco, e leva os creditos do mapa embaixo.
 */
function pdfDoRecibo(recibo, { link = '', qr = null, logo = null, mapa = null } = {}) {
  const d = recibo.dados, m = recibo.motorista || {};
  const L = 56, R = 539;     // margens esquerda e direita
  const COL2 = 330;          // inicio da segunda coluna
  const n2 = (v) => Number(v).toFixed(2);

  // O trajeto que o recibo levou e, se o app ja o tem, o mapa de ruas dele
  // (`mapa`: { base64 } de um JPEG que o servidor desenhou; imagem do
  // OpenStreetMap, que pode ser guardada e impressa). Sem trajeto valido, o
  // mapa nao entra: a imagem e do trajeto, nao do recibo.
  const T = (typeof globalThis !== 'undefined' && globalThis.Trajeto) || null;
  const pontosDoTrajeto = T && d.trajeto ? T.doRecibo(d.trajeto) : [];
  const lidoDoMapa = pontosDoTrajeto.length >= 2 && mapa && mapa.base64 ? dimensoesDoJpeg(mapa.base64) : null;
  const ruas = lidoDoMapa && lidoDoMapa.largura >= 100 && lidoDoMapa.altura >= 50 && (lidoDoMapa.canais === 3 || lidoDoMapa.canais === 1)
    ? { largura: lidoDoMapa.largura, altura: lidoDoMapa.altura, bytes: lidoDoMapa.bytes, cor: lidoDoMapa.canais === 1 ? 'DeviceGray' : 'DeviceRGB' } : null;
  const LEGENDA_1 = 'Trajeto pelo GPS do motorista (aproximado).';
  const LEGENDA_2 = 'O começo e o fim do caminho não aparecem.';
  const CREDITOS_DO_MAPA = '© OpenStreetMap contributors · © OpenMapTiles · Powered by Geoapify';

  // A pagina e montada por esta funcao, que pode rodar mais de uma vez:
  //   largo = 0   o trajeto vai na caixa ao lado da linha do tempo (o mapa de
  //               ruas, se ha; senao, o traco em vetor);
  //   largo > 0   o mapa de ruas vai largo, abaixo da linha do tempo, com essa
  //               altura em pontos;
  //   largo < 0   sem desenho do trajeto: so para medir quanto espaco sobra.
  const montar = (largo) => {
    let y = 780;               // A4 tem 842 de altura
    const linhas = [];

    const escrever = (t, x, yy, { fonte = 'F1', tam = 11 } = {}) => {
      linhas.push(`BT /${fonte} ${tam} Tf ${x} ${yy} Td (${escaparPdf(t)}) Tj ET`);
    };
    const texto = (t, { fonte = 'F1', tam = 11, dx = 0, dy = 18 } = {}) => {
      y -= dy;
      escrever(t, L + dx, y, { fonte, tam });
    };
    // Texto que pode passar da margem: a primeira linha desce `dy`, as outras
    // `entre`. Com `maximo`, o que nao coube termina em "…" — a pagina do
    // recibo online tem o texto inteiro, e o rodape nao pode invadir o QR.
    const paragrafo = (t, { tam = 12, dy = 14, entre = 13, maximo = 2, fonte = 'F1', largura } = {}) => {
      quebrarLinhas(t, tam, maximo, largura).forEach((linha, i) => texto(linha, { fonte, tam, dy: i ? entre : dy }));
    };
    // Rotulo pequeno em cima e o valor embaixo, numa coluna de `largura` pontos.
    const campo = (rotulo, valor, x, yRotulo, largura) => {
      escrever(rotulo.toUpperCase(), x, yRotulo, { fonte: 'F2', tam: 8 });
      escrever(quebrarLinhas(String(valor || '-'), 12, 1, largura)[0], x, yRotulo - 14, { tam: 12 });
    };
    const regua = () => { y -= 10; linhas.push(`${L} ${y} m ${R} ${y} l S`); };

    // Imagem do canto superior direito, numa caixa de 200 x 60 pt, por
    // contencao: o lado que bater primeiro no limite manda, e ela encosta na
    // margem direita, centrada na altura. O logo do motorista quando ha; senao a
    // marca (depende do marca.js carregado antes; sem ele o PDF sai sem imagem).
    const marca = (typeof window !== 'undefined' && window.MARCA_JPEG) || null;
    const lido = logo && logo.base64 ? dimensoesDoJpeg(logo.base64) : null;
    const comLogo = !!(lido && lido.largura > 0 && lido.altura > 0 && (lido.canais === 3 || lido.canais === 1));
    const imagem = comLogo
      ? { largura: lido.largura, altura: lido.altura, bytes: lido.bytes, cor: lido.canais === 1 ? 'DeviceGray' : 'DeviceRGB' }
      : (marca ? { largura: marca.largura, altura: marca.altura, bytes: atob(marca.base64), cor: 'DeviceRGB' } : null);
    if (imagem) {
      const escala = Math.min(200 / imagem.largura, 60 / imagem.altura);
      const larg = imagem.largura * escala, alt = imagem.altura * escala;
      linhas.push(`q ${n2(larg)} 0 0 ${n2(alt)} ${n2(R - larg)} ${n2(752 + (60 - alt) / 2)} cm /Im1 Do Q`);
    }

    texto('RECIBO DE CORRIDA', { fonte: 'F2', tam: 18, dy: 10 });
    texto(`#${recibo.rid}`, { tam: 9, dy: 16 });
    regua();

    // Simbolo da moeda de quando o recibo saiu; recibo antigo nao tem e e real.
    // Simbolo que a fonte do PDF nao tem (₡ do colon, ₲ do guarani) sai como o
    // codigo da moeda: "CRC 15.000" em vez de "? 15.000".
    const simbolo = d.moeda_simbolo || 'R$';
    const simboloNoPdf = [...simbolo].every(temWinAnsi) ? simbolo : (d.moeda || simbolo);
    texto(`${simboloNoPdf} ${d.valor_exibido}`, { fonte: 'F2', tam: 26, dy: 34 });
    campo('Pagamento', d.forma_pagamento, COL2, y + 14, R - COL2);
    regua();

    // A corrida: a data, com a distancia e a duracao ao lado, e depois a saida
    // e a chegada em linha do tempo. E o que a empresa do passageiro le para
    // aprovar a despesa.
    y -= 20;
    campo('Data da corrida', d.data_exibida || d.data, L, y, COL2 - L - 14);
    const duracao = duracaoDaCorrida(d);
    if (d.km) campo('Distância', `${d.km} km`, COL2, y, 100);
    if (duracao) campo('Duração', duracao, d.km ? COL2 + 110 : COL2, y, 99);
    y -= 14;

    // Os marcadores ficam na margem (bolinha na saida, quadrado na chegada),
    // ligados por um fio, e o texto segue alinhado com o resto da pagina. Sao
    // desenhados com curvas e linhas, sem o operador de retangulo, que aqui e
    // so do QR.
    const MX = L - 10;            // centro dos marcadores
    // O trajeto, quando o recibo levou um: uma caixa a direita da linha do
    // tempo. Os enderecos ficam na coluna da esquerda, e ganham uma linha a
    // mais para nao perder texto com a coluna mais estreita.
    // A faixa de baixo da caixa e da barra de escala: o traco e as marcas nao
    // descem ate ela (no primeiro recibo de verdade, de 04/12/2026, a chegada
    // caiu em cima do "5 km").
    const CAIXA = { x: COL2 + 14, largura: R - COL2 - 14, altura: 112, faixa: 16 };
    // Na caixa do lado vai o mapa de ruas, se ha; senao, o traco em vetor.
    const ruasDoLado = largo === 0 ? ruas : null;
    const forma = largo === 0 && !ruas && pontosDoTrajeto.length >= 2
      ? T.paraSvg(pontosDoTrajeto, { largura: CAIXA.largura, altura: CAIXA.altura - CAIXA.faixa, margem: 12 }) : null;
    const larguraDaParada = forma || ruasDoLado ? CAIXA.x - L - 16 : undefined;
    const parada = (rotulo, hora, endereco) => {
      y -= 24;
      const topo = y;
      escrever(hora ? `${hora} · ${rotulo}` : rotulo, L, y, { fonte: 'F2', tam: 10 });
      paragrafo(String(endereco || '-'), { dy: 15, largura: larguraDaParada, maximo: larguraDaParada ? 3 : 2 });
      return topo;
    };
    const ySaida = parada('SAÍDA', d.hora, d.origem);
    const yChegada = parada('CHEGADA', d.hora_fim, d.destino);
    if (forma) {
      // No PDF o y cresce para cima; no desenho, para baixo.
      const topo = ySaida + 9, x0 = CAIXA.x;
      const px = ([x, yy]) => `${n2(x0 + x)} ${n2(topo - yy)}`;
      const base = topo - CAIXA.altura;
      // Moldura, com linhas (o operador de retangulo aqui e so do QR).
      linhas.push(`q 0.8 G 0.6 w ${n2(x0)} ${n2(topo)} m ${n2(x0 + CAIXA.largura)} ${n2(topo)} l `
        + `${n2(x0 + CAIXA.largura)} ${n2(base)} l ${n2(x0)} ${n2(base)} l h S Q`);
      // O caminho, na cor da marca, com pontas e juncoes arredondadas.
      linhas.push(`q 0.106 0.31 0.659 RG 1.8 w 1 J 1 j ${forma.pontos.map((p, i) => `${px(p)} ${i ? 'l' : 'm'}`).join(' ')} S Q`);
      // Saida (bolinha) e chegada (quadrado), como na linha do tempo.
      const [sx, sy] = [x0 + forma.inicio[0], topo - forma.inicio[1]];
      const rr = 3.2, kk = 0.5523 * rr;
      linhas.push([
        `${n2(sx + rr)} ${n2(sy)} m`,
        `${n2(sx + rr)} ${n2(sy + kk)} ${n2(sx + kk)} ${n2(sy + rr)} ${n2(sx)} ${n2(sy + rr)} c`,
        `${n2(sx - kk)} ${n2(sy + rr)} ${n2(sx - rr)} ${n2(sy + kk)} ${n2(sx - rr)} ${n2(sy)} c`,
        `${n2(sx - rr)} ${n2(sy - kk)} ${n2(sx - kk)} ${n2(sy - rr)} ${n2(sx)} ${n2(sy - rr)} c`,
        `${n2(sx + kk)} ${n2(sy - rr)} ${n2(sx + rr)} ${n2(sy - kk)} ${n2(sx + rr)} ${n2(sy)} c f`,
      ].join(' '));
      const [fx, fy] = [x0 + forma.fim[0], topo - forma.fim[1]];
      const ll = 6;
      linhas.push(`${n2(fx - ll / 2)} ${n2(fy - ll / 2)} m ${n2(fx + ll / 2)} ${n2(fy - ll / 2)} l `
        + `${n2(fx + ll / 2)} ${n2(fy + ll / 2)} l ${n2(fx - ll / 2)} ${n2(fy + ll / 2)} l h f`);
      // Barra de escala no canto de baixo, e a legenda sob a caixa.
      const escala = T.escalaDoDesenho(forma.metrosPorPixel, 60);
      if (escala) {
        const ex = x0 + 6, ey = base + 5;
        linhas.push(`q 0.35 G 0.7 w ${n2(ex)} ${n2(ey + 3)} m ${n2(ex)} ${n2(ey)} l ${n2(ex + escala.pixels)} ${n2(ey)} l `
          + `${n2(ex + escala.pixels)} ${n2(ey + 3)} l S Q`);
        escrever(escala.texto, ex + escala.pixels + 4, ey - 1, { tam: 6.5 });
      }
      escrever(LEGENDA_1, x0, base - 9, { tam: 6.5 });
      escrever(LEGENDA_2, x0, base - 17, { tam: 6.5 });
      // O resto da pagina comeca abaixo da caixa e da legenda.
      y = Math.min(y, base - 20);
    }
    let comRuas = false;
    if (ruasDoLado) {
      // O mapa de ruas na mesma caixa, por contencao, encostado no alto dela.
      const topo = ySaida + 9;
      const escala = Math.min(CAIXA.largura / ruas.largura, CAIXA.altura / ruas.altura);
      const larg = ruas.largura * escala, alt = ruas.altura * escala, base = topo - alt;
      linhas.push(`q ${n2(larg)} 0 0 ${n2(alt)} ${n2(CAIXA.x)} ${n2(base)} cm /Im2 Do Q`);
      escrever(LEGENDA_1, CAIXA.x, base - 9, { tam: 6.5 });
      escrever(LEGENDA_2, CAIXA.x, base - 17, { tam: 6.5 });
      escrever(CREDITOS_DO_MAPA, CAIXA.x, base - 25, { tam: 5.5 });
      y = Math.min(y, base - 28);
      comRuas = true;
    }
    if (ruas && largo > 0) {
      // Ha espaco na pagina: o mapa de ruas vai largo, logo abaixo da linha do
      // tempo, com `largo` pontos de altura.
      y -= 14;
      const larg = largo * (ruas.largura / ruas.altura), base = y - largo;
      linhas.push(`q ${n2(larg)} 0 0 ${n2(largo)} ${n2(L)} ${n2(base)} cm /Im2 Do Q`);
      escrever(`${LEGENDA_1} ${LEGENDA_2}`, L, base - 10, { tam: 6.5 });
      escrever(CREDITOS_DO_MAPA, L, base - 18, { tam: 6.5 });
      y = base - 20;
      comRuas = true;
    }
    const r = 3.5, k = 0.5523 * r, cy = ySaida + 3.5;
    linhas.push([
      `${n2(MX + r)} ${n2(cy)} m`,
      `${n2(MX + r)} ${n2(cy + k)} ${n2(MX + k)} ${n2(cy + r)} ${n2(MX)} ${n2(cy + r)} c`,
      `${n2(MX - k)} ${n2(cy + r)} ${n2(MX - r)} ${n2(cy + k)} ${n2(MX - r)} ${n2(cy)} c`,
      `${n2(MX - r)} ${n2(cy - k)} ${n2(MX - k)} ${n2(cy - r)} ${n2(MX)} ${n2(cy - r)} c`,
      `${n2(MX + k)} ${n2(cy - r)} ${n2(MX + r)} ${n2(cy - k)} ${n2(MX + r)} ${n2(cy)} c f`,
    ].join(' '));
    const q0 = yChegada + 0.5, lado = 6.5;
    linhas.push(`${n2(MX - lado / 2)} ${n2(q0)} m ${n2(MX + lado / 2)} ${n2(q0)} l `
      + `${n2(MX + lado / 2)} ${n2(q0 + lado)} l ${n2(MX - lado / 2)} ${n2(q0 + lado)} l h f`);
    linhas.push(`q 0.55 G 0.8 w ${n2(MX)} ${n2(cy - r - 2.5)} m ${n2(MX)} ${n2(q0 + lado + 2.5)} l S Q`);

    // Passageiro: tudo opcional. Sem nome, documento, razao social nem
    // observacao, o bloco inteiro some (nada de "Passageiro: -").
    const documento = d.documento_passageiro
      ? [d.pais && d.pais !== 'BR' ? 'Documento' : 'CPF/CNPJ', d.documento_passageiro] : null;
    if (d.passageiro || documento || d.razao_social || d.observacoes) {
      regua();
      y -= 6;
      if (d.passageiro || documento) {
        y -= 16;
        // Quem viaja a trabalho precisa do documento para prestar contas; sem o
        // nome, o documento ocupa a primeira coluna.
        if (d.passageiro) campo('Passageiro', d.passageiro, L, y, documento ? COL2 - L - 14 : R - L);
        if (documento) campo(documento[0], documento[1], d.passageiro ? COL2 : L, y, R - COL2);
        y -= 14;
      }
      // Sem a razao social, o CNPJ nao fecha a despesa na contabilidade.
      if (d.razao_social) {
        texto('RAZÃO SOCIAL', { fonte: 'F2', tam: 8, dy: 20 });
        paragrafo(String(d.razao_social));
      }
      if (d.observacoes) {
        texto('OBSERVAÇÕES', { fonte: 'F2', tam: 8, dy: 20 });
        paragrafo(String(d.observacoes));
      }
    }

    regua();
    texto('MOTORISTA', { fonte: 'F2', tam: 8, dy: 22 });
    paragrafo(m.full_name || '-', { maximo: 1 });
    paragrafo(`Placa ${m.plate || '-'}${m.city ? ' - ' + m.city : ''}`, { tam: 10, maximo: 1 });
    if (m.license_number) texto(`Alvará ${m.license_number}`, { tam: 10, dy: 13 });
    // Cooperativa com o CNPJ (perfil do site): o que a empresa do passageiro
    // procura para aceitar o reembolso.
    if (m.coop_name || m.coop_cnpj) {
      paragrafo(`Cooperativa ${[m.coop_name, m.coop_cnpj ? 'CNPJ ' + m.coop_cnpj : ''].filter(Boolean).join(' - ')}`, { tam: 10, dy: 13, maximo: 1 });
    }
    if (m.whatsapp) texto(`WhatsApp ${m.whatsapp}`, { tam: 10, dy: 13 });

    // O recibo circula entre passageiros; o telefone impresso traz corrida nova.
    if (m.whatsapp) {
      regua();
      texto('Precisou de corrida? Me chame no WhatsApp:', { fonte: 'F2', tam: 10, dy: 22 });
      texto(m.whatsapp, { fonte: 'F2', tam: 14, dy: 17 });
    }

    // Ate onde o texto desceu, antes do QR: e o que diz quanto espaco sobra.
    const yConteudo = y;

    // QR do recibo online no canto de baixo, com a legenda ao lado. Cada modulo
    // e um quadrado de 3 pt (cerca de 1 mm impresso): numero inteiro, para as
    // linhas encostarem sem fresta no leitor de PDF. A margem branca do padrao
    // (4 modulos) sobra no papel em volta: o conteudo de cima termina mais alto.
    if (qr && qr.length) {
      const n = qr.length, passo = 3;
      const x0 = R - n * passo, y0 = 96;
      const quadrados = [];
      qr.forEach((linha, l) => {
        for (let c = 0; c < n;) {
          if (linha[c] !== '1') { c++; continue; }
          let fim = c;
          while (fim < n && linha[fim] === '1') fim++;
          // No PDF o y cresce para cima: a primeira linha da matriz fica no topo.
          quadrados.push(`${x0 + c * passo} ${y0 + (n - 1 - l) * passo} ${(fim - c) * passo} ${passo} re`);
          c = fim;
        }
      });
      linhas.push(`q 0 g ${quadrados.join(' ')} f Q`);
      // A legenda fica a esquerda do QR, em altura fixa — a menos que o texto
      // de cima ja tenha chegado ali: entao desce junto. O rodape continua folgado.
      y = Math.min(168, y - 14);
      texto('Aponte a câmera do celular', { fonte: 'F2', tam: 10, dy: 14 });
      texto('para abrir este recibo online:', { tam: 10, dy: 14 });
      if (link) texto(link, { tam: 8, dy: 14 });
    }

    // Linhas legais. Com o logo do motorista o recibo nao faz propaganda nossa:
    // diz so o que a lei pede e de quem e a imagem. A denuncia vai pelo endereco
    // do proprio recibo, que e onde a pagina online tem o botao.
    y = 74;
    texto('Este recibo não é documento fiscal.' + (comLogo ? ' Logotipo enviado pelo motorista.' : ''), { tam: 8, dy: 0 });
    if (link) texto(`Para denunciar este recibo: ${link}/denunciar`, { tam: 8, dy: 11 });

    return { linhas, imagem, comLogo, comRuas, yConteudo };
  };

  // Com o mapa de ruas, a pagina e medida antes: se sobram pelo menos 150 pt
  // entre o fim do texto e o QR, o mapa vai largo (as ruas ficam legiveis no
  // papel); senao, fica na caixa do lado.
  let pagina = montar(0);
  if (ruas) {
    const piso = qr && qr.length ? 96 + qr.length * 3 + 16 : 100;
    const livre = montar(-1).yConteudo - piso - 34;      // 14 de respiro em cima, 20 de legenda
    const altura = Math.min((R - L) * (ruas.altura / ruas.largura), livre);
    if (altura >= 150) pagina = montar(altura);
  }
  const { linhas, imagem, comLogo, comRuas } = pagina;
  const fluxo = linhas.join('\n');

  const objetos = [
    '<</Type/Catalog/Pages 2 0 R>>',
    '<</Type/Pages/Kids[3 0 R]/Count 1>>',
    '<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]' +
      `/Resources<</Font<</F1 4 0 R/F2 5 0 R>>${imagem || comRuas ? `/XObject<<${imagem ? '/Im1 7 0 R' : ''}${comRuas ? `/Im2 ${imagem ? 8 : 7} 0 R` : ''}>>` : ''}>>` +
      '/Contents 6 0 R>>',
    '<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>',
    '<</Type/Font/Subtype/Type1/BaseFont/Helvetica-Bold/Encoding/WinAnsiEncoding>>',
    `<</Length ${fluxo.length}>>\nstream\n${fluxo}\nendstream`,
  ];
  if (imagem) {
    // JPEG entra no PDF como esta (DCTDecode). atob devolve string binaria,
    // um caractere por byte — o mesmo formato do resto do arquivo, entao os
    // deslocamentos do xref continuam contando certo.
    objetos.push(
      `<</Type/XObject/Subtype/Image/Width ${imagem.largura}/Height ${imagem.altura}` +
      `/ColorSpace/${imagem.cor}/BitsPerComponent 8/Filter/DCTDecode/Length ${imagem.bytes.length}>>\n` +
      `stream\n${imagem.bytes}\nendstream`);
  }
  if (comRuas) {
    // O mapa de ruas, do mesmo jeito: o JPEG como veio do servidor.
    objetos.push(
      `<</Type/XObject/Subtype/Image/Width ${ruas.largura}/Height ${ruas.altura}` +
      `/ColorSpace/${ruas.cor}/BitsPerComponent 8/Filter/DCTDecode/Length ${ruas.bytes.length}>>\n` +
      `stream\n${ruas.bytes}\nendstream`);
  }

  let pdf = '%PDF-1.4\n';
  const offsets = [];
  objetos.forEach((corpo, i) => {
    offsets.push(pdf.length);
    pdf += `${i + 1} 0 obj\n${corpo}\nendobj\n`;
  });

  const inicioXref = pdf.length;
  pdf += `xref\n0 ${objetos.length + 1}\n0000000000 65535 f \n`;
  offsets.forEach((o) => { pdf += String(o).padStart(10, '0') + ' 00000 n \n'; });
  pdf += `trailer\n<</Size ${objetos.length + 1}/Root 1 0 R>>\nstartxref\n${inicioXref}\n%%EOF`;

  const bytes = bytesLatin1(pdf);
  let bin = '';
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin);
}

if (typeof module !== 'undefined') module.exports = { pdfDoRecibo, duracaoDaCorrida, dimensoesDoJpeg, quebrarLinhas, larguraDe };
