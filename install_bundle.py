"""Builds the platform-native physics kernel inside an extracted bundle and records provenance.

usage: install_bundle.py <bundle_root>
Linux: compiles charles/motor/kernel.cpp with g++ under the name kernel.dll, the name the
protected arena.py loads, and links mujoco.dll to the MuJoCo shared library. The protected
source files are never edited. Windows (local smoke tests): copies the kernel named by
CHARLES_LOCAL_KERNEL. Writes PLATFORM.json; fidelity is then proven by the parity experiment.
"""
import hashlib, json, os, platform, shutil, subprocess, sys
from pathlib import Path


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def mujoco_alias():
    import mujoco
    pkg = Path(mujoco.__file__).parent
    alias = pkg / 'mujoco.dll'
    if alias.exists():
        return alias
    libs = sorted(Path(sys.prefix).rglob('libmujoco.so*')) or sorted(pkg.parent.rglob('libmujoco.so*'))
    if not libs:
        raise SystemExit('libmujoco.so nao encontrado')
    alias.symlink_to(libs[0])
    return alias


def main():
    root = Path(sys.argv[1]).resolve()
    src = root / 'charles' / 'motor' / 'kernel.cpp'
    out = root / 'charles' / 'motor' / 'kernel.dll'
    import mujoco
    info = dict(system=platform.system(), machine=platform.machine(), python=platform.python_version(),
                mujoco=mujoco.__version__, mj_version=mujoco.mj_version(), kernel_cpp=sha(src))
    if os.name == 'nt':
        local = os.environ.get('CHARLES_LOCAL_KERNEL')
        if not local:
            raise SystemExit('defina CHARLES_LOCAL_KERNEL para teste local no Windows')
        shutil.copy2(local, out)
        info['compiler'] = 'msvc (local copy)'
    else:
        inc = Path(mujoco.__file__).parent / 'include'
        if not (inc / 'mujoco' / 'mujoco.h').exists():
            hits = sorted(Path(sys.prefix).rglob('mujoco/mujoco.h'))
            if not hits:
                raise SystemExit('headers do MuJoCo nao encontrados')
            inc = hits[0].parent.parent
        cmd = ['g++', '-std=c++17', '-O2', '-fPIC', '-shared', '-ffp-contract=off', '-fno-fast-math',
               '-D__declspec(x)=', f'-I{inc}', str(src), '-o', str(out)]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode:
            raise SystemExit('falha ao compilar kernel:\n' + r.stderr)
        info['compiler'] = subprocess.run(['g++', '--version'], capture_output=True, text=True).stdout.splitlines()[0]
        info['flags'] = cmd[1:7]
        info['mujoco_alias'] = str(mujoco_alias().resolve())
    info['kernel_bin'] = sha(out)
    probe = subprocess.run([sys.executable, '-c', 'import charles.motor.arena as a,mujoco as m;print(a.K.abi(),m.mj_version())'],
                           cwd=root, env=os.environ | {'PYTHONPATH': str(root)}, capture_output=True, text=True, timeout=300)
    if probe.returncode:
        raise SystemExit('arena nao carregou:\n' + probe.stderr[-3000:])
    info['abi'] = probe.stdout.split()
    (root / 'PLATFORM.json').write_text(json.dumps(info, indent=1))
    print(json.dumps(info))


if __name__ == '__main__':
    main()
