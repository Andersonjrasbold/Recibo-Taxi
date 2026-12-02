/* Configuração do app nativo.
 *
 * Uma chave pública do RevenueCat por loja: lá dentro, o app do iPhone e o do
 * Android são dois apps diferentes, cada um com a sua. Elas são públicas de
 * propósito — o SDK roda no aparelho, então qualquer um consegue lê-las. Quem
 * NÃO pode vir para cá é a secret key: ela vive só no servidor.
 *
 * Com a chave da plataforma vazia o app funciona normalmente; só a tela de
 * assinatura avisa que a compra ainda não está disponível.
 */
window.RC_CHAVES = {
  ios: 'appl_rvDzWnllpOOmfaHAKcbpDVYetps',
  android: 'goog_VckMEzIGFTMkTrkmKdxCaRIXPBs',
};

/* Quando a cópia do Caixa no servidor começa: 15/12/2026, 0h de Brasília. É a
 * CAIXA_A_PARTIR do servidor (app.py), a data que a Política anuncia. Antes
 * dela o app nem manda os lançamentos (ver o passarCaixa no app.js): guarda
 * tudo no aparelho e, a partir da data, manda o que estiver no Caixa. Se a data
 * do servidor mudar, esta muda junto.
 *
 * O "||" é só para o teste (mobile/testes), que põe outra data antes deste
 * arquivo para conferir o envio em qualquer dia.
 */
window.CAIXA_A_PARTIR = window.CAIXA_A_PARTIR || '2026-12-15T00:00:00-03:00';

/* PROTÓTIPO: gravar o trajeto da corrida pelo GPS, com o Waze ou o Maps na
 * frente (mobile/www/trajeto.js). DESLIGADO: com false, o app se comporta
 * exatamente como a 1.8 e nem chama o plugin de localizacao em segundo plano.
 * So o build interno de teste liga, por cima, sem comitar (veja
 * mobile/testes/ligar-trajeto.sh). Nada do trajeto vai ao servidor nem ao
 * recibo: fica no aparelho, no cartao "Trajeto gravado (protótipo)".
 *
 * O "||" e para o teste, que liga a flag antes deste arquivo.
 */
window.TRAJETO_PROTOTIPO = window.TRAJETO_PROTOTIPO || false;
