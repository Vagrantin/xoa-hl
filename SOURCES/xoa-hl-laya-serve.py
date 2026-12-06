"""laya-serve for the XOA-HL appliance: same server, lower-memory weight loading.

Stock Laya builds the model in fp32 and copies a full in-memory state dict into it,
peaking near 1.4 GB, which the OOM killer stops on XOA-HL. Here the checkpoint
(already sha256-verified by Laya) is mapped read-only and assigned in place:
  - the 256k-token embedding table stays bf16 and file-backed; lookups touch only used rows;
  - every other parameter is converted to fp32, so compute keeps fp32 speed on AVX-only CPUs.
Measured on the Dev host twin (2 vCPU, 2 GiB): about 1.1 GB peak, 2.5 to 3 s per request.
"""
import json
import mmap
import os
import struct
import warnings


def mkl_instructions(flags):
    """Highest MKL instruction set the kernel reports for this CPU."""
    if {'avx512f', 'avx512bw', 'avx512vl', 'avx512dq'} <= flags:
        return 'AVX512'
    if {'avx2', 'fma'} <= flags:
        return 'AVX2'
    return 'AVX' if 'avx' in flags else 'SSE4_2'


def cap_mkl(cpuinfo='/proc/cpuinfo'):
    # MKL detects AVX-512 in some Xen guests that lack it, then dies on SIGILL.
    if 'MKL_ENABLE_INSTRUCTIONS' in os.environ:
        return
    try:
        with open(cpuinfo) as handle:
            line = next(l for l in handle if l.startswith('flags'))
    except (OSError, StopIteration):
        return
    os.environ['MKL_ENABLE_INSTRUCTIONS'] = mkl_instructions(set(line.split(':', 1)[1].split()))


# Must run before torch loads MKL.
cap_mkl()

import torch  # noqa: E402
import safetensors.torch  # noqa: E402

DTYPES = {'BF16': torch.bfloat16, 'F16': torch.float16, 'F32': torch.float32, 'I64': torch.int64}
LARGE_VOCABULARY = 100000


def mapped_load_file(path, device='cpu'):
    """safetensors.torch.load_file replacement returning tensors backed by a read-only map."""
    with open(path, 'rb') as stream:
        size = struct.unpack('<Q', stream.read(8))[0]
        header = json.loads(stream.read(size))
        view = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ)
    base, tensors = 8 + size, {}
    for name, meta in header.items():
        if name == '__metadata__':
            continue
        start, end = meta['data_offsets']
        dtype = DTYPES[meta['dtype']]
        count = (end - start) // torch.empty((), dtype=dtype).element_size()
        tensors[name] = torch.frombuffer(view, dtype=dtype, count=count, offset=base + start).view(meta['shape'])
    return tensors


class MappedEmbedding(torch.nn.Module):
    """Keeps a large bf16 table file-backed and returns fp32 rows."""

    def __init__(self, embedding):
        super().__init__()
        self.weight = embedding.weight
        self.padding_idx = embedding.padding_idx

    def forward(self, ids):
        return torch.nn.functional.embedding(ids, self.weight, self.padding_idx).float()


def finish(model):
    for parent in list(model.modules()):
        for name, child in list(parent.named_children()):
            if isinstance(child, torch.nn.Embedding) and child.num_embeddings >= LARGE_VOCABULARY:
                setattr(parent, name, MappedEmbedding(child))
    mapped = {id(module.weight) for module in model.modules() if isinstance(module, MappedEmbedding)}
    for param in model.parameters():
        if id(param) not in mapped and param.dtype != torch.float32:
            param.data = param.data.float()
    for owner in model.modules():
        for key, buffer in list(owner._buffers.items()):
            if buffer is not None and buffer.is_floating_point() and buffer.dtype != torch.float32:
                owner._buffers[key] = buffer.float()


def install():
    # The map is read-only by design; torch warns because it cannot write to it.
    warnings.filterwarnings('ignore', message='.*non-writable.*')
    safetensors.torch.load_file = mapped_load_file
    from laya import common
    original = common.DecisionModel.load_state_dict

    def load_state_dict(self, state, strict=True, assign=False):
        result = original(self, state, strict=strict, assign=True)
        finish(self)
        return result
    common.DecisionModel.load_state_dict = load_state_dict


if __name__ == '__main__':
    install()
    from laya.serve import main
    main()
