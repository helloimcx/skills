#!/usr/bin/env python3
"""Basic standalone SVG checks, plus optional PNG preview (CairoSVG)."""
import argparse
import math
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

NS = '{http://www.w3.org/2000/svg}'
URL = re.compile(r'url\(\s*[\"\']?([^\s\)\"\']+)[\"\']?\s*\)', re.I)


def check(path):
    raw = path.read_bytes()
    if re.search(rb'<!\s*(DOCTYPE|ENTITY)\b', raw, re.I):
        return ['DOCTYPE/entity declarations are not supported'], []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        return [f'Invalid XML: {exc}'], []
    errors, warnings, ids, refs = [], [], set(), set()
    if root.tag != NS + 'svg':
        errors.append('Root must be SVG in the SVG namespace')
    try:
        view = [float(n) for n in re.split(r'[\s,]+', root.get('viewBox', '').strip())]
        if len(view) != 4 or not all(map(math.isfinite, view)) or min(view[2:]) <= 0:
            raise ValueError
    except ValueError:
        errors.append('viewBox must contain four finite numbers with positive width/height')
    if root.find(NS + 'title') is None or root.find(NS + 'desc') is None:
        warnings.append('Add title and desc for accessibility')
    for elem in root.iter():
        tag = elem.tag.split('}')[-1]
        if tag in ('script', 'foreignObject', 'image', 'style', 'animate', 'animateMotion', 'animateTransform', 'set'):
            errors.append(f'Unsupported element: {tag} (use static native shapes and inline presentation attributes)')
        ident = elem.get('id')
        if ident:
            if ident in ids:
                errors.append(f'Duplicate id: {ident}')
            ids.add(ident)
        for key, value in elem.attrib.items():
            key = key.split('}')[-1]
            if key.lower().startswith('on'):
                errors.append(f'Event handler not allowed: {key}')
            if '@import' in value.lower() or '\\' in value:
                errors.append(f'Unsupported CSS import or escape: {key}')
            if key in ('href', 'src'):
                if value.startswith('#'):
                    refs.add(value[1:])
                else:
                    errors.append(f'External reference not allowed: {value}')
            if key in ('aria-labelledby', 'aria-describedby'):
                refs.update(value.split())
            for ref in URL.findall(value):
                if ref.startswith('#'):
                    refs.add(ref[1:])
                else:
                    errors.append(f'External URL not allowed: {ref}')
    errors.extend(f'Unresolved reference: #{ref}' for ref in sorted(refs - ids))
    return errors, warnings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('svg', type=Path)
    parser.add_argument('--png', type=Path, help='Render PNG preview with CairoSVG')
    args = parser.parse_args()
    try:
        errors, warnings = check(args.svg)
    except OSError as exc:
        print(exc, file=sys.stderr)
        return 1
    for msg in warnings:
        print('WARN:', msg)
    for msg in errors:
        print('ERROR:', msg, file=sys.stderr)
    if errors:
        return 1
    print('PASS: basic XML, viewBox, ID/reference and static markup checks')
    if args.png:
        try:
            import cairosvg
            cairosvg.svg2png(url=str(args.svg), write_to=str(args.png))
            print('Rendered:', args.png)
        except Exception as exc:
            print(f'Render failed: {exc}', file=sys.stderr)
            return 2
    print('Visual review still required: overlap, clipping, font fallback and routing are not checked.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
