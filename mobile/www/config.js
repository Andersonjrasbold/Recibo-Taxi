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

/* GPS em segundo plano na corrida: gravar o trajeto com o Waze ou o Maps na
 * frente (mobile/www/trajeto.js). DESLIGADO: com false, o app nem chama o
 * plugin de localizacao em segundo plano, e somem as tres coisas que dependem
 * dele: o cartao "Trajeto da corrida" (e o trajeto no recibo), o km medido e
 * o "Taxímetro pelo GPS". So o build interno de teste liga, por cima, sem
 * comitar (veja mobile/testes/ligar-trajeto.sh).
 *
 * Antes de ligar num build de loja: a Politica e os Termos precisam dizer que
 * o caminho e gravado e que o traco sem as pontas vai ao servidor dentro do
 * recibo, e as fichas de privacidade das duas lojas mudam (localizacao
 * precisa). O nome da flag ficou do tempo do prototipo.
 *
 * O "||" e para o teste, que liga a flag antes deste arquivo.
 */
window.TRAJETO_PROTOTIPO = window.TRAJETO_PROTOTIPO || false;
