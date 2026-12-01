#!/usr/bin/env python3
"""Confere o manifesto MESCLADO do Android depois de compilar.

    python3 mobile/testes/conferir-manifesto.py [caminho-do-AndroidManifest.xml]

O manifesto que vai para o Play e a soma do nosso com o de cada biblioteca, e
quem decide os conflitos e a mesclagem do Gradle. Tres coisas ja deram errado
ou dariam, e so aparecem no resultado:

  - o plugin do trajeto declara o GPS sem "required" (vale como obrigatorio):
    o Play tiraria do catalogo os aparelhos sem GPS;
  - ACCESS_BACKGROUND_LOCATION exigiria declaracao propria no Play;
  - receiver de boot e de geofence, que o app nao usa.

Sai com 1 se alguma regra falhar. No fim, lista o que mudou em relacao ao
manifesto da versao 1.8 (permissoes, servicos, receivers), que e o que
interessa as declaracoes das lojas.
"""
import sys
import pathlib
import xml.etree.ElementTree as ET

A = '{http://schemas.android.com/apk/res/android}'
AQUI = pathlib.Path(__file__).resolve().parent
PADRAO = AQUI.parent / 'android/app/build/intermediates/merged_manifests/release/processReleaseManifest/AndroidManifest.xml'

# Manifesto mesclado da 1.8 (build 29), para comparar.
PERMISSOES_DA_1_8 = {
    'android.permission.ACCESS_COARSE_LOCATION', 'android.permission.ACCESS_FINE_LOCATION',
    'android.permission.ACCESS_NETWORK_STATE', 'android.permission.INTERNET', 'android.permission.VIBRATE',
    'br.com.recibotaxi.app.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION', 'com.android.vending.BILLING',
}
SERVICO = 'com.capgo.capacitor_background_geolocation.BackgroundGeolocationService'


def main():
    caminho = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else PADRAO
    raiz = ET.parse(caminho).getroot()
    app = raiz.find('application')
    permissoes = {e.get(A + 'name') for e in raiz.findall('uses-permission')}
    recursos = {e.get(A + 'name'): e.get(A + 'required') for e in raiz.findall('uses-feature')}
    servicos = {e.get(A + 'name'): e for e in app.findall('service')}
    receivers = {e.get(A + 'name') for e in app.findall('receiver')}

    falhas = []

    def regra(nome, cond, extra=''):
        print(('OK    ' if cond else 'FALHA ') + nome + ('' if cond or not extra else ' :: ' + str(extra)))
        if not cond:
            falhas.append(nome)

    regra('sem ACCESS_BACKGROUND_LOCATION', 'android.permission.ACCESS_BACKGROUND_LOCATION' not in permissoes)
    regra('sem RECEIVE_BOOT_COMPLETED', 'android.permission.RECEIVE_BOOT_COMPLETED' not in permissoes)
    for nome in ('android.hardware.location', 'android.hardware.location.gps', 'android.hardware.location.network'):
        regra(f'{nome} nao e obrigatorio', recursos.get(nome) == 'false', recursos.get(nome))
    obrigatorios = sorted(n for n, r in recursos.items() if r != 'false')
    regra('nenhum recurso de aparelho obrigatorio', not obrigatorios, obrigatorios)
    regra('sem receiver de geofence nem de boot do plugin',
          not any('capacitor_background_geolocation' in (r or '') for r in receivers), sorted(receivers))
    s = servicos.get(SERVICO)
    if s is None:
        print('--    o servico do trajeto nao esta no manifesto (build sem o plugin)')
    else:
        regra('servico do trajeto: tipo "location"', s.get(A + 'foregroundServiceType') == 'location', s.get(A + 'foregroundServiceType'))
        regra('servico do trajeto: nao exportado', s.get(A + 'exported') == 'false', s.get(A + 'exported'))
        regra('com o servico, vem a permissao FOREGROUND_SERVICE_LOCATION', 'android.permission.FOREGROUND_SERVICE_LOCATION' in permissoes)

    print('\nPermissoes novas em relacao a 1.8:')
    for p in sorted(permissoes - PERMISSOES_DA_1_8) or ['(nenhuma)']:
        print('  +', p)
    print('Permissoes da 1.8 que sairam:')
    for p in sorted(PERMISSOES_DA_1_8 - permissoes) or ['(nenhuma)']:
        print('  -', p)
    print('Servicos:')
    for n, e in sorted(servicos.items()):
        print('  ', n, '| tipo:', e.get(A + 'foregroundServiceType') or '-', '| exportado:', e.get(A + 'exported') or '-')
    print('Receivers:')
    for n in sorted(receivers) or ['(nenhum)']:
        print('  ', n)

    print(f"\n{'FALHAS: ' + str(len(falhas)) if falhas else 'Manifesto conferido.'}")
    sys.exit(1 if falhas else 0)


if __name__ == '__main__':
    main()
