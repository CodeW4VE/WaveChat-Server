#!/usr/bin/env python3
"""Servidor local para probar los emotes ANIMADOS (WaveChat F2) sin tocar produccion.

Baja de Discord el .gif de cada emote animado, arma un manifest.json igual al de
produccion pero con el campo `gif`, y lo sirve en 127.0.0.1:8146. Despues, en el
cliente:

    "manifestUrl": "http://127.0.0.1:8146/manifest.json"

y `/wm sync` (o reiniciar el juego). Al terminar la prueba se devuelve a
https://api.w4ve.xyz/v1/emotes/manifest.json.

    python3 tools/emote_gif_local.py <emote_map.json> [carpeta]

El emote_map.json sale del volumen del bot: trae el id de Discord de cada emote,
que es lo unico que no esta en el manifest publico.
"""
import functools
import http.server
import json
import os
import sys
import urllib.request

PORT = 8146
UA = 'MineWave (https://w4ve.xyz, 2.0)'


def build(map_path, out_dir):
    emap = json.load(open(map_path, encoding='utf-8'))
    os.makedirs(out_dir, exist_ok=True)
    emotes = []
    bajados = 0
    for name, v in emap.items():
        entry = {'name': name, 'codepoint': v['codepoint'],
                 'animated': bool(v.get('animated')), 'file': name.lower() + '.png'}
        if entry['animated']:
            gif = name.lower() + '.gif'
            dest = os.path.join(out_dir, gif)
            if not os.path.exists(dest):
                url = 'https://cdn.discordapp.com/emojis/{}.gif?size=64'.format(v['id'])
                try:
                    req = urllib.request.Request(url, headers={'User-Agent': UA})
                    with urllib.request.urlopen(req, timeout=20) as r:
                        data = r.read()
                    with open(dest + '.tmp', 'wb') as f:
                        f.write(data)
                    os.replace(dest + '.tmp', dest)
                    bajados += 1
                except Exception as e:
                    print('  {} fallo: {}'.format(gif, e))
            if os.path.exists(dest):
                entry['gif'] = gif
        emotes.append(entry)
    emotes.sort(key=lambda x: x['codepoint'])
    # La version cambia respecto de produccion a proposito: asi el cliente
    # regenera su pack y recarga en vez de creer que ya esta al dia.
    manifest = {'version': 'localgif', 'count': len(emotes), 'emotes': emotes}
    with open(os.path.join(out_dir, 'manifest.json'), 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False)
    con_gif = sum(1 for e in emotes if 'gif' in e)
    print('{} emotes, {} con gif ({} bajados ahora)'.format(len(emotes), con_gif, bajados))
    return out_dir


def main():
    map_path = sys.argv[1]
    out_dir = sys.argv[2] if len(sys.argv) > 2 else 'emote-gif-local'
    build(map_path, out_dir)
    # Los PNG no se copian: los emotes ya estan embebidos en el jar, el manifest
    # local solo agrega la parte animada.
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=out_dir)
    print('sirviendo en http://127.0.0.1:{}/manifest.json'.format(PORT))
    http.server.HTTPServer(('127.0.0.1', PORT), handler).serve_forever()


if __name__ == '__main__':
    main()
