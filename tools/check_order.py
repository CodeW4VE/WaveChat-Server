#!/usr/bin/env python3
"""Que un parche no use nada que se defina mas abajo en el archivo.

Esto es lo que tiro el bot el 8-ago: el bloque de menciones usaba `_wc_re`, que
se define despues, y el modulo revienta al importarse con un NameError. Probar
la funcion aislada no lo detecta (en el test le pasas el nombre a mano); hay que
mirar el archivo COMPLETO y en orden.
"""
import ast
import sys


def globals_defined_before(tree, line):
    """Nombres asignados o importados en el nivel superior antes de `line`."""
    names = set()
    for node in tree.body:
        if getattr(node, 'lineno', 0) >= line:
            break
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                names.add((a.asname or a.name).split('.')[0])
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    names.add(t.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
    return names


def all_top_level_names(tree):
    """Todo lo que este archivo define en su nivel superior."""
    return globals_defined_before(tree, float('inf'))


def main(path, prefix=None):
    """Sin prefijo se miran TODOS los nombres del archivo, que es lo correcto.

    El prefijo existia porque el checker nacio para los parches `_wc`, pero el
    fallo que persigue no distingue de quien es el nombre: un modulo revienta
    igual al importarse use `_wc_re` o `_rcon_password` antes de tiempo. Se
    miran solo los nombres que este archivo define, asi que un builtin o un
    import de otro sitio no cuentan como falso positivo.
    """
    src = open(path, encoding='utf-8').read()
    tree = ast.parse(src)
    ours = all_top_level_names(tree)
    bad = []
    for node in tree.body:
        # Solo el codigo de nivel superior corre al importar: lo de dentro de una
        # funcion se resuelve cuando se llama, y para entonces ya existe todo.
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        available = globals_defined_before(tree, getattr(node, 'lineno', 0))
        for sub in ast.walk(node):
            if not (isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load)):
                continue
            if prefix and not sub.id.startswith(prefix):
                continue
            if sub.id in ours and sub.id not in available:
                bad.append((sub.lineno, sub.id))
    if bad:
        for line, name in sorted(set(bad)):
            print('  FALLA linea {}: usa {} antes de definirlo'.format(line, name))
        print('\n{} usos adelantados'.format(len(set(bad))))
        return 1
    print('OK: nada se usa antes de definirse ({})'.format(
        'prefijo ' + prefix if prefix else 'todos los nombres del archivo'))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None))
