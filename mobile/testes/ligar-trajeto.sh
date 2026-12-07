#!/bin/sh
# Liga o GPS em segundo plano da corrida (trajeto, km medido e taximetro do
# app; a flag TRAJETO_PROTOTIPO do config.js) so nas COPIAS do www/ que entram no
# build nativo (android/app/src/main/assets/public e ios/App/App/public). O git
# ignora as duas, entao a flag ligada nunca e comitada: o www/config.js segue
# com TRAJETO_PROTOTIPO desligada.
#
#   cd mobile && npx cap sync && ./testes/ligar-trajeto.sh [android|ios]
#
# Rodar DEPOIS do "cap sync" (ele copia o www/ de novo e desliga) e ANTES de
# compilar. Sem argumento, liga nas duas plataformas.
#
# Build com a flag ligada e para teste interno. Nao vai para as lojas.
set -e
AQUI="$(cd "$(dirname "$0")/.." && pwd)"
case "${1:-todas}" in
  android) ALVOS="$AQUI/android/app/src/main/assets/public/config.js" ;;
  ios) ALVOS="$AQUI/ios/App/App/public/config.js" ;;
  *) ALVOS="$AQUI/android/app/src/main/assets/public/config.js
$AQUI/ios/App/App/public/config.js" ;;
esac
echo "$ALVOS" | while IFS= read -r ALVO; do
  if [ ! -f "$ALVO" ]; then echo "nao achei $ALVO (rode 'npx cap sync' antes)"; exit 1; fi
  if ! grep -q "TRAJETO_PROTOTIPO = true" "$ALVO"; then
    printf '\n/* BUILD DE TESTE INTERNO: prototipo do trajeto ligado (mobile/testes/ligar-trajeto.sh). */\nwindow.TRAJETO_PROTOTIPO = true;\n' >> "$ALVO"
  fi
  echo "trajeto ligado em $ALVO"
done
