"""Image self-test. --build: static checks during docker build. Default: also probes the GPU."""
import ctypes, json, subprocess, sys, tempfile
from pathlib import Path


def main():
    import mujoco, numpy, scipy, pydantic, torch
    report = dict(python=sys.version.split()[0], mujoco=mujoco.__version__, mj_version=mujoco.mj_version(),
                  numpy=numpy.__version__, scipy=scipy.__version__, pydantic=pydantic.__version__, torch=torch.__version__,
                  torch_cuda=torch.version.cuda)
    alias = Path(mujoco.__file__).with_name('mujoco.dll')
    ctypes.CDLL(str(alias))
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / 'k.cpp'
        src.write_text('#include <mujoco/mujoco.h>\nextern "C" __declspec(dllexport) int abi(){return mjVERSION_HEADER;}\n')
        inc = Path(mujoco.__file__).parent / 'include'
        subprocess.run(['g++', '-std=c++17', '-O2', '-fPIC', '-shared', '-D__declspec(x)=', f'-I{inc}', str(src), '-o', f'{d}/k.so'], check=True)
        report['abi_ok'] = ctypes.CDLL(f'{d}/k.so').abi() == mujoco.mj_version()
    if '--build' not in sys.argv:
        report['cuda'] = torch.cuda.is_available()
        if report['cuda']:
            report['device'] = torch.cuda.get_device_name(0)
            x = torch.randn(4096, 4096, device='cuda')
            torch.cuda.synchronize()
            report['matmul_ok'] = bool(torch.isfinite(x @ x).all())
    print(json.dumps(report))
    assert report['abi_ok']


if __name__ == '__main__':
    main()
