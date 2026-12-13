"""Runs one experiment script with the closed benchmarks sealed.

usage: guard_run.py <bundle_root> <script> [args...]
Seals before any experiment code runs: scenarios.independent() and scenarios.final() raise,
and arena.World refuses scenes whose split is 'test' or 'final'. The bundle never carries the
A10 file (runs/benchmark.json); this is the second lock.
"""
import os, runpy, sys
from pathlib import Path


class Sealed(RuntimeError):
    pass


def seal():
    from charles.motor import arena, scenarios

    def closed(*a, **k):
        raise Sealed('benchmark fechado: independent/final nao podem rodar na nuvem')

    scenarios.independent = closed
    scenarios.final = closed
    init = arena.World.__init__

    def guarded(self, c, *a, **k):
        if getattr(c, 'split', 'train') in ('test', 'final') or getattr(c, 'task', '') == 'A10':
            raise Sealed('cena de benchmark fechado recusada na nuvem')
        return init(self, c, *a, **k)

    arena.World.__init__ = guarded
    return arena


def main():
    root, script, args = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3:]
    if (root / 'runs' / 'benchmark.json').exists():
        sys.exit('bundle invalido: contem o arquivo A10')
    sys.path.insert(0, str(root))
    os.chdir(root)
    seal()
    sys.argv = [script, *args]
    runpy.run_path(str(root / script), run_name='__main__')


if __name__ == '__main__':
    main()
