"""Publish/check the editor-core visual contract. Run --check in CI; no runtime checkout dependency."""
import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / 'FlopsWeb/src/flowdoc-editor-core'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    source = CORE / 'protocol/visual-v1.json'
    data = json.loads(source.read_text(encoding='utf-8'))
    assert data['version'] == 1, 'Update both protocol consumers before changing the version'
    outputs = {
        ROOT / 'backend/agent/protocols/visual-v1.json': source.read_text(encoding='utf-8'),
        CORE / 'protocol/visualProtocol.js': '// Generated from visual-v1.json; verify with scripts/sync_flowdoc_protocol.py --check.\nexport default ' + json.dumps(data, ensure_ascii=False, indent=2) + '\n',
    }
    for path, expected in outputs.items():
        if args.check:
            assert path.read_text(encoding='utf-8') == expected, f'Protocol drift: {path}; run scripts/sync_flowdoc_protocol.py'
        else:
            path.write_text(expected, encoding='utf-8', newline='\n')


if __name__ == '__main__':
    main()
