"""Merge the existing approved adapter offline into a new immutable directory."""

import json
import logging
import os
import subprocess
import sys

from backend.qwen_relevance import ADAPTER_SHA, MODEL_DIR, ROOT, Reranker, encode, file_hash
from backend.job_relevance import MODEL_VERSION

logger = logging.getLogger(__name__)


def main(*, verify_existing=False):
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer
    torch.set_num_threads(4)
    source = ROOT / 'data/model-comparison-20261204'
    adapter = source / 'runs/qwen-small-empirical-cuts-v2/training/adapter'
    if file_hash(adapter / 'adapter_model.safetensors') != ADAPTER_SHA:
        raise ValueError('The approved trained adapter changed')
    if verify_existing:
        if not MODEL_DIR.is_dir() or (MODEL_DIR / 'relevance-manifest.json').exists():
            raise ValueError('Only an unfinished export can be verified in place')
    else:
        MODEL_DIR.mkdir(parents=True, exist_ok=False)
    tokenizer = AutoTokenizer.from_pretrained(source / 'models/qwen-small', local_files_only=True, trust_remote_code=False)
    base = AutoModelForCausalLM.from_pretrained(source / 'models/qwen-small', local_files_only=True,
        trust_remote_code=False, use_safetensors=True, dtype=torch.float32, disable_mmap=True)
    model = PeftModel.from_pretrained(base, adapter, is_trainable=False)
    model.eval()
    model.config.use_cache = False
    samples = [('Python SQL project and internship.', 'Software Engineer', 'Build Python services and query SQL.'),
               ('Accounting and audit experience.', 'Software Engineer', 'Build Python services and query SQL.')]
    yes, no = (tokenizer.convert_tokens_to_ids(token) for token in ('yes', 'no'))

    def scores(active):
        values = []
        with torch.inference_mode():
            for sample in samples:
                output = active(**encode(tokenizer, *sample), logits_to_keep=1).logits
                values.append(torch.sigmoid(output[0, -1, yes] - output[0, -1, no]).item())
        return torch.tensor(values)

    expected = scores(model)
    merged = model.merge_and_unload(safe_merge=True)
    torch.testing.assert_close(scores(merged), expected, rtol=1e-5, atol=1e-6)
    if not verify_existing:
        merged.save_pretrained(MODEL_DIR, safe_serialization=True)
        tokenizer.save_pretrained(MODEL_DIR)
    # Verify the bytes, not just a pair of predictions: a changed frozen weight
    # can be too small to affect those predictions detectably.
    from safetensors import safe_open
    with safe_open(str(MODEL_DIR / 'model.safetensors'), framework='pt', device='cpu', backend='pread') as saved:
        state = merged.state_dict()
        aliases = {}
        # Safetensors stores the shared embedding/output matrix once. Check
        # actual parameter identity before accepting that specific omission.
        if (merged.config.tie_word_embeddings
                and merged.get_input_embeddings().weight is merged.get_output_embeddings().weight
                and 'lm_head.weight' not in saved.keys()):
            aliases['lm_head.weight'] = 'model.embed_tokens.weight'
        if set(saved.keys()) != set(state) - set(aliases):
            raise ValueError('Exported tensor names differ')
        for name, tensor in state.items():
            if not torch.equal(saved.get_tensor(aliases.get(name, name)), tensor):
                raise ValueError('Exported tensor differs from merged weights')
        del state
    for path in MODEL_DIR.iterdir():
        if path.is_file():
            with path.open('r+b') as stream:
                stream.flush()
                os.fsync(stream.fileno())
    manifest = dict(version=MODEL_VERSION, adapter_sha256=ADAPTER_SHA,
                    base_revision='e61197ed45024b0ed8a2d74b80b4d909f1255473',
                    files={path.name: file_hash(path) for path in MODEL_DIR.iterdir() if path.is_file()})
    (MODEL_DIR / 'relevance-manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    # Reload the saved export using the production loader, independent of PEFT.
    del base, model, merged
    loaded = Reranker()
    actual = torch.tensor([loaded.score(*sample) for sample in samples])
    torch.testing.assert_close(actual, expected, rtol=1e-5, atol=1e-6)
    if any(file_hash(MODEL_DIR / name) != checksum for name, checksum in manifest['files'].items()):
        raise ValueError('Export changed during inference')
    del loaded
    # A fresh process catches differences hidden by exporter-local state/caches.
    check = '''import json,sys,torch
from backend.qwen_relevance import Reranker
model=Reranker(sys.argv[1])
samples=[('Python SQL project and internship.','Software Engineer','Build Python services and query SQL.'),
         ('Accounting and audit experience.','Software Engineer','Build Python services and query SQL.')]
actual=torch.tensor([model.score(*sample) for sample in samples])
torch.testing.assert_close(actual,torch.tensor(json.loads(sys.argv[2])),rtol=1e-5,atol=1e-6)
'''
    subprocess.run([sys.executable, '-B', '-c', check, str(MODEL_DIR), json.dumps(expected.tolist())],
                   cwd=ROOT, timeout=180, check=True, capture_output=True, text=True)
    if any(file_hash(MODEL_DIR / name) != checksum for name, checksum in manifest['files'].items()):
        raise ValueError('Export changed after independent validation')
    logger.info('Offline export and reloaded prediction parity passed: samples=%s', len(samples))
    return 0


if __name__ == '__main__':
    from safetensors import SafetensorError
    logging.basicConfig(level=logging.INFO)
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, AssertionError, subprocess.SubprocessError, SafetensorError) as error:
        logger.error('Offline export failed (%s); existing experiment assets were retained.', type(error).__name__)
        raise SystemExit(1) from error
