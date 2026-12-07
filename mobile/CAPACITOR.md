# App nativo — decisões de arquitetura

## Não usamos `server.url`

A tentação é apontar o WebView para `https://recibo-taxi.vercel.app` e pronto.
Não fazemos isso, por dois motivos independentes:

**1. A Apple rejeita.** Guideline 4.2 (Minimum Functionality): "Your app should
include features, content, and UI that elevate it beyond a repackaged website."
Ter login e conteúdo do usuário **não** imuniza — há rejeição textual da Apple
derrubando exatamente esse argumento. Híbrido parcial também cai.

**2. Não resolve o problema do motorista.** Com `server.url`, sem rede o app é
uma tela branca. O taxista trabalha em garagem e túnel.

A própria doc do Capacitor diz, no código-fonte da configuração:
`server.url` → *"This is not intended for use in production."*

## O que fazemos

Bundle **totalmente local** em `www/`. O recibo é gerado no aparelho:
o `rid` nasce de `crypto.getRandomValues`, o recibo é montado e renderizado
localmente, e vai para uma fila em IndexedDB. A rede entra só na sincronização.

O servidor trata o mesmo `rid` como o mesmo recibo (`POST /api/recibos` é
idempotente), então reenviar a fila nunca duplica.

## Autenticação

Token, não cookie. O WebView roda em `capacitor://localhost` (iOS) ou
`https://localhost` (Android) — origem diferente da API, então o cookie de
sessão não viajaria. `POST /api/login` devolve o `access_token` do Supabase,
que o app guarda e manda como `Bearer`.

O CORS da API responde só a essas origens, e sem `Allow-Credentials`.

Senha esquecida: a tela de login tem "Esqueci minha senha", que chama
`POST /api/recuperar-senha` com o e-mail. O link chega por e-mail e abre a
página do site (`/redefinir-senha/<token>`), porque a senha vive no Supabase
Auth e a troca acontece no servidor. O motorista cria a senha nova no
navegador e volta ao app para entrar. A resposta da API é a mesma exista ou
não a conta, e há teto de 5 pedidos por e-mail e 30 por IP ao dia.

## Comandos

```bash
npm run sync      # copia www/ para os projetos nativos
npm run ios       # abre no Xcode
npm run android   # abre no Android Studio
```

## Publicar no TestFlight

**Use o script, não os comandos soltos:**

```bash
./mobile/subir_build.sh
```

Ele faz `cap sync`, arquiva, **abre o pacote e procura sonda de teste e cópia
duplicada antes de enviar**, e aborta se achar. Também recusa começar se já
houver outro `xcodebuild` rodando. As duas travas existem porque as duas coisas
já aconteceram. Os comandos abaixo são o que o script roda, para referência.


Tudo por linha de comando, sem abrir o Xcode. Precisa da chave de API da App
Store Connect com papel **Admin** (`Z53W4BVFVV`, em
`~/Credenciais/Recibo-Taxi/apple/`). A chave de App Manager não consegue
criar o certificado de distribuição, e o `exportArchive` falha com
"Cloud signing permission error".

```bash
# 1. Bundle novo dentro do projeto iOS
npm run sync

# 2. Número do build: tem de subir a cada envio, a Apple recusa repetido
sed -i '' 's/CURRENT_PROJECT_VERSION = 5;/CURRENT_PROJECT_VERSION = 6;/g' \
  ios/App/App.xcodeproj/project.pbxproj

# 3. Arquivar, assinado na nuvem
CHAVE="$HOME/Credenciais/Recibo-Taxi/apple/AuthKey_Z53W4BVFVV.p8"
ISSUER=1a48f074-d9f7-4c4a-b9c9-7f172ac0d5a5
cd ios/App
xcodebuild -project App.xcodeproj -scheme App -configuration Release \
  -destination 'generic/platform=iOS' -archivePath /tmp/ReciboTaxi.xcarchive \
  -allowProvisioningUpdates -authenticationKeyPath "$CHAVE" \
  -authenticationKeyID Z53W4BVFVV -authenticationKeyIssuerID "$ISSUER" archive

# 4. Exportar E enviar: o ExportOptions.plist tem destination=upload
xcodebuild -exportArchive -archivePath /tmp/ReciboTaxi.xcarchive \
  -exportOptionsPlist ../ExportOptions.plist -exportPath /tmp/upload \
  -allowProvisioningUpdates -authenticationKeyPath "$CHAVE" \
  -authenticationKeyID Z53W4BVFVV -authenticationKeyIssuerID "$ISSUER"
```

A Apple leva alguns minutos processando. Depois, para o build chegar ao
testador, ainda é preciso anexá-lo ao grupo interno e escrever a nota
"O que testar", pelo site do App Store Connect ou pela API
(`POST /v1/betaGroups/{id}/relationships/builds` e
`PATCH /v1/betaBuildLocalizations/{id}`; a localização pt-BR já existe, então
é PATCH, não POST — o POST responde 409).

`DEVELOPMENT_TEAM = C78J3R5666` já está no `project.pbxproj`. Sem ele o
archive sai assinado com o certificado de desenvolvimento e não sobe.

## Ver uma tela no simulador sem fazer login

Injete uma sonda em `ios/App/App/public/index.html` — a **cópia**, nunca em
`www/`; o próximo `npm run sync` apaga. Num `<script>` colocado **antes** do
`app.js`, remova `access_token` e `refresh_token` do `localStorage`: sem isso
a fila tenta subir os dados de mentira para produção. Depois, no `load`, grave
recibos com `salvarRecibo()` e chame `mostrarHistorico()`, `abrirRecibo()` etc.

`open -a Simulator` é obrigatório: sem janela o WKWebView não compõe e a
captura sai preta. A captura é `xcrun simctl io <id> screenshot x.png`, que
não pede permissão de gravação de tela. Ao terminar,
`xcrun simctl uninstall <id> br.com.recibotaxi.app` apaga os dados da sonda.

Três armadilhas que já custaram tempo:

- **Rode `npm run sync` ANTES de instalar a sonda.** Senão a sonda anterior
  continua no arquivo e as duas rodam juntas — uma abre o menu, a outra mede
  outra coisa, e você depura um estado que não existe.
- **Limpe o `localStorage` no topo da sonda**, não só os tokens. O aparelho
  guarda o estado da execução passada e ele reaparece na seguinte.
- **`xcrun simctl uninstall` antes de instalar**, para o IndexedDB não vir
  junto da rodada anterior.
- **Apague as cópias que o iCloud cria.** A pasta do projeto está sincronizada,
  e o iCloud duplica arquivo com um número no nome: `index.html` vira também
  `index 2.html`. O `cap sync` só sobrescreve os arquivos que conhece, então a
  cópia sobrevive, e o Xcode empacota tudo o que estiver em `public/`. Foi
  assim que um `index 2.html` **com sonda dentro** subiu para o TestFlight nos
  builds 6 a 10. O app carrega `index.html` e nunca executou a sonda, mas
  código de teste não viaja junto com o app. A suíte agora barra isso; para
  limpar à mão:

  ```bash
  find . -name "* [0-9].*" -not -path "*/node_modules/*" -not -path "*/.git/*" \
    -not -path "*/DerivedData/*" -delete
  ```

E cuidado com `grep -c` dentro de uma cadeia `&&`: contagem zero devolve
status 1 e o resto da linha não roda. Já aconteceu de a sonda nunca ser
instalada e eu passar vinte minutos investigando o app limpo.


## Testar o fluxo da corrida sem simulador

```bash
node mobile/testes/rodar.mjs                     # confere o fluxo; sai com 1 se falhar
node mobile/testes/rodar.mjs fotos <pasta>       # uma foto de cada tela, em 390 px
node mobile/testes/caixa.mjs                     # as contas do caixa (caixa.js), no Node, em 1 s
```

Copia o `www/` para uma pasta temporária, injeta `testes/sonda-corrida.html`
antes do `config.js`, serve em localhost e controla o Chrome sem janela pelo
protocolo de depuração. A sonda simula o GPS, o geocodificador e a resposta da
estimativa; nada sai para a produção. O `www/` de verdade não é tocado.

São três partes, nesta ordem: o fluxo (`c=asserts`, sem sessão), o envio com o
servidor simulado (`c=rede`, que termina com os dados e o envio do caixa) e as
telas do caixa da 1.8 (`c=caixa`: dia, mês, lançamento, cartão do início e o
"Quanto cobrou?" do fim da corrida). As fotos do caixa são as `c=caixa&passo=N`.

A cópia do Caixa no servidor só começa em 13/12/2026, 0h de Brasília
(`CAIXA_A_PARTIR` no `config.js`, a mesma data do `app.py`): antes dela o app
nem manda o `POST /api/lancamentos`. A sonda põe essa data no passado, para
conferir o envio em qualquer dia; as verificações da data a põem no futuro e a
devolvem. Se a data do servidor mudar, a do `config.js` muda junto.

Por que não o simulador: em 2026-10-03 ele caiu duas vezes no meio da rodada
("server died", "Data Migration Failed") com a memória da máquina no limite.
Por que não `--virtual-time-budget`: com IndexedDB o tempo virtual não anda e o
Chrome nunca termina. O que este teste não cobre são os plugins nativos de
verdade — permissão, GPS, endereço, abrir o Waze —, que se testam no aparelho.

## Logo do motorista no recibo (app 1.9)

Só no Pro, e só depois de a equipe aprovar a imagem (o servidor decide; ver
"Logo do motorista" no README da raiz). No app:

- **Meus dados** tem o bloco "Seu logo no recibo", fora do formulário. O estado
  vem de `GET /api/logo`; o envio é `POST /api/logo` (`imagem_base64` + `aceite`)
  e a remoção, `POST /api/logo/remover`. Só GET e POST: o CORS não libera outro
  verbo. A imagem é reduzida no aparelho antes de subir (lado maior de até
  1320 px). No Grátis o bloco fica travado: a prévia não sai do aparelho, e o
  caminho é a assinatura do app.
- **O botão de escolher é um `<label>` do campo de arquivo**, e não um botão com
  `click()` por script: o toque abre o seletor do sistema como gesto do
  motorista. No iPhone o seletor oferece "Tirar foto", e sem a
  `NSCameraUsageDescription` do `Info.plist` o app fecha nesse toque. No Android
  não há permissão de câmera: o logo vem do seletor de arquivo.
- **O JPEG do logo aprovado fica no aparelho** (IndexedDB, loja `logos`, banco na
  versão 3), por id. O recibo guarda o `logo_id` na **emissão** (logo aprovado +
  Pro + imagem no aparelho) e o manda em `POST /api/recibos`: a página online
  sai igual ao PDF que o passageiro recebeu. Sem sinal, vale o que está no
  aparelho.
- **Limpeza:** nenhum logo usado por recibo do aparelho é apagado; os outros
  somem no "Sair" e quando o logo muda.
- **PDF (`pdf.js`):** o logo entra como está (DCTDecode), numa caixa de 200 x 60
  pt. As medidas e o espaço de cor saem do próprio arquivo (`dimensoesDoJpeg`);
  o que não for JPEG legível cai para a marca do Recibo Táxi.

Os testes ficam em `mobile/testes/sonda-corrida.html`, modo `#c=logo`, e rodam
com o resto (`node mobile/testes/rodar.mjs`).

## Corrida com GPS: chegada, trajeto no recibo e taxímetro do app

Três coisas, pedidas em 03/12/2026 depois do teste do build 32:

1. **Chegada pelo GPS** (vale sempre, com ou sem a flag). Ao encerrar, o app
   olha a posição uma vez, com o app aberto, e compara com o destino digitado
   (geocodificador nativo, nos dois sentidos). Parou a mais de 400 m do
   destino, ou não achou o destino no mapa: o campo "Chegada (sai no recibo)"
   vem com o endereço de onde parou. Parou perto: fica o que o motorista
   digitou, e o endereço do GPS fica a um toque. O campo é dele: pode corrigir.
   A posição não é guardada; só o texto, dentro da corrida.
2. **Trajeto no recibo** (com a flag). O cartão "Trajeto da corrida" mostra o
   caminho sem as pontas e a caixa "Mostrar o trajeto no recibo", marcada de
   saída. Marcada, o recibo leva `dados.trajeto` (polyline, precisão 5, até 500
   pontos): a tela do recibo e o PDF desenham em vetor, sem internet, e o
   `POST /api/recibos` manda o campo (o servidor de antes ignora; o novo
   guarda e mostra na página). O km do recibo vem medido pelo GPS.
   **Mapa de ruas.** Depois que o recibo sobe, o app busca o mapa de ruas do
   trajeto (`GET /api/trajeto/<rid>/mapa`: imagem do Geoapify, com dados do
   OpenStreetMap, que pode ser guardada e impressa), guarda por recibo
   (IndexedDB versão 4, loja `mapas`) e o mostra na tela do recibo e no PDF:
   largo, abaixo da linha do tempo, quando sobra espaço na página; na caixa ao
   lado da linha do tempo quando não. Sem o mapa (sem sinal, servidor sem a
   chave), ficam os desenhos em vetor. Mapa do Google não serve aqui: os
   termos dele proíbem guardar a imagem e pô-la num PDF.
3. **Taxímetro pelo GPS** (com a flag). Chave na tela da corrida, que lembra a
   última escolha. Ligada, o valor corre na tela (bandeirada + km acima da
   velocidade de transição + hora parada abaixo dela, com a tarifa e a bandeira
   do motorista) e, ao encerrar, entra no "Quanto cobrou?" com a conta
   embaixo. O que o motorista digitou nunca é trocado. **Não é taxímetro
   aferido** (Portaria Inmetro 124/2022): a tela diz isso, e o valor do recibo
   é o que o motorista confirma. Corrida esquecida aberta: se o carro parou há
   mais de 10 minutos, o fim oferece "Encerrar às HH:MM".

**Banco do aparelho fora do ar (build 35).** No iPhone, depois de um tempo em
segundo plano (a corrida inteira, com o Waze na frente), o WebKit pode perder a
ligação com o IndexedDB: todo pedido falha até a página recarregar. No build 34
isso fez o "Gerar recibo" do fim da corrida não reagir, sem mensagem (a tela só
abria depois de ler o banco). Agora: cada abertura do banco tem prazo de 5 s e
uma segunda tentativa; a tela do recibo abre antes de ler o banco; ao voltar do
segundo plano o banco é conferido (`conferirBanco`) e, se não responde, a
página recarrega sozinha quando não há nada digitado a perder
(`recuperarBanco`, no máximo uma vez por minuto) e volta para a corrida; e os
últimos erros ficam anotados no aparelho (`erros_recentes`) e vão no "Enviar
diagnóstico".

**Mapa que não aparecia no app (build 36).** No primeiro recibo de verdade com
o mapa (07/12), a página pública mostrou o mapa de ruas e o app ficou no desenho
simples. O app pedia o mapa uma vez só, logo depois de o recibo subir: se esse
pedido falhasse (o sinal trocando na chegada, o servidor ainda desenhando), a
tela não pedia de novo até o recibo ser reaberto. Agora a tela do recibo fica de
olho (`acompanharMapa`): pede de novo em 5 s e em 20 s, e outra vez quando o app
volta do segundo plano ou o sinal volta; são 3 pedidos seguidos por recibo e
depois uma pausa de 10 minutos (antes era "3 por abertura do app", e o app do
celular fica aberto por dias). O mapa que chega por qualquer caminho (a fila, a
tela, o PDF) vai para a tela na hora, e vale mesmo se o banco do aparelho não o
guardar. O resultado de cada pedido fica em `mapa_pedidos` e vai no "Enviar
diagnóstico". De quebra: havia duas funções `redesenharReciboAberto` no
`app.js`, e a do mapa nunca rodava (o JavaScript fica com a de baixo, calado);
o `trajeto.mjs` agora confere que nenhuma função é declarada duas vezes.

A flag continua **desligada** no repositório. Antes de ligar num build de
loja: Política e Termos (o caminho gravado, o traço no servidor, o taxímetro),
fichas de privacidade das duas lojas (localização precisa) e a declaração de
serviço em primeiro plano do Google Play.

O gravador, com a flag ligada:

- ao tocar em "Abrir no Waze", "Abrir no Google Maps" ou "Começar sem abrir o
  mapa", liga o plugin `@capgo/background-geolocation` (8.6.5, versão fixa) e
  só depois abre o mapa;
- grava até o "Encerrar corrida". No Android, aparece a notificação "Gravando o
  trajeto da corrida"; no iPhone, a pílula azul da localização;
- no fim da corrida, mostra o cartão "Trajeto da corrida": o desenho e a caixa
  do recibo; recolhidos em "Números do GPS (teste interno)", o km pelo GPS ao
  lado do km da rota estimada, pontos, precisão, buracos e a conta do
  taxímetro.

**Do que é gravado, só o traço sem as pontas sai do aparelho**, dentro do
recibo, e só com a caixa marcada. Os pontos brutos e o traço inteiro ficam no
aparelho e somem quando a corrida some (recibo gerado, "Só lançar no caixa" ou
"Não lançar"). Sobra um histórico de números, sem coordenadas, para o botão
"Enviar diagnóstico".

A flag é `window.TRAJETO_PROTOTIPO`, no `www/config.js`, e fica **desligada**
no repositório: desligada, o plugin nem é chamado, e somem o cartão do
trajeto, o km medido e a chave do taxímetro (a sonda confere isso). Para o build de teste, ela é ligada só na cópia que entra no
pacote, que o git ignora:

```bash
# Android (APK de depuração, para instalar pelo cabo ou mandar o arquivo)
cd mobile && npx cap sync android && ./testes/ligar-trajeto.sh android
cd android && JAVA_HOME=/opt/homebrew/opt/openjdk@21 ./gradlew --no-daemon assembleDebug
python3 ../testes/conferir-manifesto.py app/build/intermediates/merged_manifests/debug/processDebugManifest/AndroidManifest.xml

# iPhone (TestFlight interno). O número do build precisa ser maior que o último enviado.
TRAJETO=1 ./mobile/subir_build.sh
```

Testes, sem aparelho:

```bash
node mobile/testes/trajeto.mjs               # as contas (inclusive o taxímetro) e o gravador, com plugin falso, no Node
SO=trajeto node mobile/testes/rodar.mjs      # o fluxo na tela (c=trajeto): gravação, chegada, taxímetro e recibo, no Chrome sem janela
```

Onde está cada coisa: `www/trajeto.js` (contas, taxímetro e gravador); no
`www/app.js`, as seções "Fim da corrida: a chegada de verdade", "Trajeto pelo
GPS" e "Taxímetro do app"; o desenho no PDF, no `www/pdf.js`;
`android/app/src/main/AndroidManifest.xml` e `ios/App/App/Info.plist`.

Armadilhas, todas tratadas no código e com teste onde dá:

- **iPhone pede "Sempre".** Com `backgroundMessage`, o plugin chama
  `requestAlwaysAuthorization`. O `start()` vai com `requestPermissions:false`,
  e a permissão continua a ser pedida pelo `@capacitor/geolocation`, em
  "Durante o uso".
- **O `start()` não espera o serviço.** No Capacitor ele é um método "de
  callback": o que devolve resolve quando o pedido sai do JavaScript. O
  gravador faz em seguida um `checkPermissions()` ao mesmo plugin, que só
  responde depois de o código nativo do `start()` ter rodado (no Android os
  métodos de plugin rodam em fila numa thread só). No Android, o app ainda
  espera 300 ms antes de abrir o mapa.
- **Android 14+**: serviço em primeiro plano de localização só nasce com o app
  na tela. Por isso o `<a>` do Waze não segue sozinho com a flag ligada: o app
  segura o toque, liga o GPS e navega (`sairParaOMapa`).
- **GPS obrigatório no manifesto.** O plugin declara
  `android.hardware.location.gps` sem `required`; o nosso manifesto usa
  `tools:node="replace"`. Sempre conferir o manifesto mesclado
  (`conferir-manifesto.py`).
- **Receivers de geofence e de boot** do plugin saem (`tools:node="remove"`),
  junto com a permissão `RECEIVE_BOOT_COMPLETED`.
- **Ícone da notificação.** O plugin acha o ícone pelo nome, em tempo de
  execução; o `shrinkResources` do build de release o tiraria do pacote, e sem
  ícone o serviço cai. O `res/raw/keep.xml` o mantém.
- **Localização aproximada.** No Android o plugin usa o GPS, que exige a
  precisa, e falha calado: o app confere antes e não grava. No iPhone não dá
  para saber antes; o cartão marca "aproximada" quando a precisão dos pontos é
  de quilômetros.
- **`hidden` num `<svg>`** não funciona pela propriedade do JavaScript (o
  atributo fica). O desenho mora numa `div`, e é ela que some.

O que só o aparelho responde (ver o roteiro no PR): se o iOS mantém a gravação
com o Waze na frente e a tela apagada; se Samsung e Xiaomi matam o serviço;
"Permitir uma vez" no iPhone; gasto de bateria; e a diferença entre o km do GPS
e o do taxímetro.

## Campo de data e hora do iOS

`input[type="date"]` e `input[type="time"]` não encolhem abaixo da largura do
próprio texto. Numa tela de 402 pt, os dois lado a lado mediam 207 pt cada numa
coluna de 177, e a página passava a rolar de lado. Diminuir a fonte não muda
nada — o mínimo é do controle nativo, não do texto. `min-width:0` no item do
grid também não basta.

O que resolve é `-webkit-appearance:none`. O campo passa a obedecer à coluna,
continua mostrando a data por extenso e continua abrindo o seletor do sistema.
Medido no simulador, com `getBoundingClientRect()`, antes e depois.

## Compra falhando com "(23)" no TestFlight: o que era

Dois dias de "não foi possível concluir a compra (23)" — CONFIGURATION_ERROR do
RevenueCat, que significa "a StoreKit não devolveu nenhum produto". Contrato,
banco, formulários fiscais, IDs de produto, chave pública, preço e
disponibilidade do **app**: tudo estava certo e nada disso era a causa.

A causa era a **assinatura em `MISSING_METADATA`**. Assinatura nesse estado não
é devolvida pelo sandbox — `Product.products(for:)` volta vazio — e o TestFlight
compra no sandbox. Eu tinha lido "Preparar para envio" num print e descartado
essa pista; aquele era o estado da *versão* da assinatura
(`subscriptionVersions`), não da assinatura. O campo `state` de
`/v1/subscriptions/{id}` não é legado e não mente. Confie nele.

O que faltava, com localização, imagem de revisão, grupo e preço em BRA já
certos: **disponibilidade e preço só no Brasil, com o app à venda em 175
territórios.** Ao colocar a assinatura em todos os territórios, o estado virou
`READY_TO_SUBMIT` na hora:

```
GET  /v1/subscriptions/{id}/prices?include=subscriptionPricePoint   → ponto de preço BRA
GET  /v1/subscriptionPricePoints/{ponto}/equalizations              → 174 pontos equivalentes
POST /v1/subscriptionAvailabilities   availableInNewTerritories: true, 175 territórios
POST /v1/subscriptionPrices           um por território, com o ponto equalizado
```

Regra que fica: app e assinatura têm de estar à venda nos **mesmos** lugares.
Vale igual no Google Play — plano base sem preço numa região é o mesmo buraco.
