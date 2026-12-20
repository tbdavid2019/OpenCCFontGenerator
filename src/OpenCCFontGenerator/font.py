from collections import defaultdict
import base64
import copy
from datetime import date
from itertools import chain, groupby
import json
import math
import os
from os import path
import subprocess
import re
import stat
import tempfile

try:
    from fontTools.ttLib import TTFont
except ImportError:
    TTFont = None

HERE = path.abspath(path.dirname(__file__))

# Define the max entries size in a subtable.
SUBTABLE_MAX_COUNT = 4000

def grouper(iterable, n=SUBTABLE_MAX_COUNT):
    iterator = iter(iterable)
    while True:
        lst = []
        try:
            for _ in range(n):
                lst.append(next(iterator))
        except StopIteration:
            if lst:
                yield lst
            break
        yield lst

def grouper2(iterable, n=SUBTABLE_MAX_COUNT, key=None):
    for _, vx in groupby(iterable, key=key):
        for vs in grouper(vx, n):
            yield vs

# An opentype font can hold at most 65535 glyphs.
MAX_GLYPH_COUNT = 65535

# otfccbuild can copy Top DICT values into each CID FontDict. fontTools ignores
# these entries while compiling, so remove them explicitly before recompiling.
CFF_INVALID_FONTDICT_KEYS = (
    'FontBBox',
    'ItalicAngle',
    'StrokeWidth',
    'UnderlinePosition',
    'UnderlineThickness',
    'isFixedPitch',
)

def build_cmap_rev(obj):
    cmap_rev = defaultdict(list)
    for codepoint, glyph_name in obj['cmap'].items():
        cmap_rev[glyph_name].append(codepoint)
    return cmap_rev

def get_lookup_values(obj, table_name):
    '''Return lookup dictionaries for an OpenType table when present.'''
    table = obj.get(table_name)
    if not isinstance(table, dict):
        return ()
    lookups = table.get('lookups')
    if not isinstance(lookups, dict):
        return ()
    return lookups.values()

def _resolve_font_number(input_path, ttc_index=None):
    '''Return FontTools fontNumber: explicit index, 0 for TTC/OTC collections, or -1.'''
    if ttc_index is not None:
        return int(ttc_index)
    if str(input_path).lower().endswith(('.ttc', '.otc')):
        return 0
    return -1

def detect_output_extension(input_path, ttc_index=None):
    '''Return '.otf' when the input font uses CFF/CFF2 outlines, otherwise '.ttf'.'''
    lower_path = str(input_path).lower()
    fallback_ext = '.otf' if lower_path.endswith('.otf') else '.ttf'
    if TTFont is None:
        return fallback_ext
    font_number = _resolve_font_number(input_path, ttc_index)
    try:
        with open(input_path, 'rb') as fp:
            font = TTFont(fp, fontNumber=font_number, lazy=True)
            try:
                return '.otf' if ('CFF ' in font or 'CFF2' in font) else '.ttf'
            finally:
                font.close()
    except Exception:
        return fallback_ext

def is_cff_font(input_path, ttc_index=None):
    '''Return whether a font uses CFF outlines.'''
    if TTFont is None:
        return False
    font_number = _resolve_font_number(input_path, ttc_index)
    font = TTFont(input_path, fontNumber=font_number, lazy=True)
    try:
        return 'CFF ' in font
    finally:
        font.close()

def normalize_otf_for_otfcc(input_path, ttc_index=None):
    '''
    Make a browser-safe CFF copy before passing it through otfcc.

    otfccbuild 0.10.4 can merge adjacent stem hint operators and create a
    Type 2 CharString whose operand stack exceeds the CFF1 limit of 48.
    Chromium/Firefox OTS rejects the entire font in that case. Removing CFF
    hints before otfcc preserves outlines and layout tables while avoiding
    the invalid rewrite.
    '''
    if TTFont is None:
        raise ImportError("fonttools is required to normalize CFF fonts")
    fd, normalized_path = tempfile.mkstemp(suffix='.otf')
    os.close(fd)
    try:
        font_number = _resolve_font_number(input_path, ttc_index)
        font = TTFont(input_path, fontNumber=font_number, lazy=False)
        try:
            cff = font['CFF '].cff
            cff.desubroutinize()
            cff.remove_hints()
            font.save(normalized_path)
        finally:
            font.close()
    except Exception:
        if os.path.exists(normalized_path):
            os.remove(normalized_path)
        raise
    return normalized_path

def validate_font_output(output_path):
    '''Fully load and compile every generated OpenType table.'''
    if TTFont is None:
        return
    font = TTFont(output_path, lazy=False, checkChecksums=2)
    try:
        for table_tag in font.keys():
            if table_tag != 'GlyphOrder':
                font.getTableData(table_tag)
        if 'name' in font:
            for record in font['name'].names:
                record.toUnicode()
    finally:
        font.close()

def normalize_generated_font(output_path):
    '''Recompile generated CFF data to drop invalid otfcc FontDict entries.'''
    if TTFont is None:
        return
    font = TTFont(output_path, lazy=False, checkChecksums=2)
    try:
        if 'CFF ' not in font:
            return
        # Accessing the parsed CFF object marks the table for recompilation;
        # otherwise TTFont.save() may copy the original binary table verbatim.
        cff = font['CFF '].cff
        for top_dict in cff.topDictIndex:
            for font_dict in getattr(top_dict, 'FDArray', ()) or ():
                raw_dict = getattr(font_dict, 'rawDict', None)
                if raw_dict:
                    for key in CFF_INVALID_FONTDICT_KEYS:
                        raw_dict.pop(key, None)
        output_dir = path.dirname(path.abspath(output_path))
        suffix = path.splitext(output_path)[1] or '.otf'
        output_mode = stat.S_IMODE(os.stat(output_path).st_mode)
        fd, normalized_path = tempfile.mkstemp(dir=output_dir, suffix=suffix)
        os.close(fd)
        try:
            font.save(normalized_path)
            os.chmod(normalized_path, output_mode)
            os.replace(normalized_path, output_path)
        finally:
            if os.path.exists(normalized_path):
                os.remove(normalized_path)
    finally:
        font.close()

def load_font(path, ttc_index=None):
    '''Load a font as a JSON object.'''
    temp_ttf = None
    normalized_otf = None
    if path.lower().endswith('.woff2'):
        if TTFont is None:
            raise ImportError("Please install fonttools and brotli to support WOFF2: pip install fonttools brotli")
        print(f"Decompressing WOFF2 to temporary TTF: {path}")
        font = TTFont(path)
        fd, temp_ttf = tempfile.mkstemp(suffix='.ttf')
        os.close(fd)
        try:
            font.flavor = None
            font.save(temp_ttf)
        finally:
            font.close()
        path = temp_ttf

    try:
        if ttc_index is None and str(path).lower().endswith(('.ttc', '.otc')):
            ttc_index = 0
        if is_cff_font(path, ttc_index=ttc_index):
            print(f"Normalizing CFF outlines for browser compatibility: {path}")
            normalized_otf = normalize_otf_for_otfcc(path, ttc_index=ttc_index)
            path = normalized_otf
            ttc_index_args = ()
        else:
            ttc_index_args = () if ttc_index is None else ('--ttc-index', str(ttc_index))
        obj = json.loads(subprocess.check_output(
            ('otfccdump', path, *ttc_index_args)))
        obj['cmap_rev'] = build_cmap_rev(obj)
    finally:
        if normalized_otf and os.path.exists(normalized_otf):
            os.remove(normalized_otf)
        if temp_ttf and os.path.exists(temp_ttf):
            os.remove(temp_ttf)
            
    return obj

def save_font(obj, output_path, output_woff2=False):
    '''Save a font object to file.'''
    log_file = "opencc_gen_debug.log"
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(f"\n--- Save Session: {date.today().isoformat()} ---\n")
        f.write(f"save_font called with output_path='{output_path}', output_woff2={output_woff2}\n")
        
        if 'cmap_rev' in obj:
            del obj['cmap_rev']
            
        output_dir = path.dirname(path.abspath(output_path))
        os.makedirs(output_dir, exist_ok=True)
        suffix = path.splitext(output_path)[1] or '.otf'
        output_mode = stat.S_IMODE(os.stat(output_path).st_mode) if os.path.exists(output_path) else 0o644
        fd, built_path = tempfile.mkstemp(dir=output_dir, suffix=suffix)
        os.close(fd)
        os.remove(built_path)

        f.write("Executing otfccbuild...\n")
        try:
            subprocess.run(
                ('otfccbuild', '-o', built_path),
                input=json.dumps(obj), encoding='utf-8', check=True)
            normalize_generated_font(built_path)
            validate_font_output(built_path)
            os.chmod(built_path, output_mode)
            os.replace(built_path, output_path)
            f.write(f"OpenType output validated successfully: {output_path}\n")
        except Exception as exc:
            f.write(f"ERROR: Font build or validation failed: {exc}\n")
            raise
        finally:
            if os.path.exists(built_path):
                os.remove(built_path)
        
        if output_woff2:
            f.write("WOFF2 output requested. Checking for fonttools...\n")
            if TTFont is None:
                f.write("CRITICAL ERROR: TTFont is None! fonttools or brotli is NOT installed in this environment.\n")
                raise ImportError("fonttools and brotli are required to output WOFF2 fonts")

            woff2_path = os.path.splitext(output_path)[0] + '.woff2'
            f.write(f"Target WOFF2 path: {woff2_path}\n")
            fd_w2, tmp_woff2 = tempfile.mkstemp(dir=output_dir, suffix='.woff2')
            os.close(fd_w2)
            os.remove(tmp_woff2)

            try:
                f.write(f"Compressing to WOFF2: {woff2_path} ...\n")
                print(f"Compressing to WOFF2: {woff2_path} ...")
                font = TTFont(output_path)
                try:
                    font.flavor = 'woff2'
                    font.save(tmp_woff2)
                finally:
                    font.close()
                if not os.path.isfile(tmp_woff2) or os.path.getsize(tmp_woff2) == 0:
                    raise RuntimeError(f"WOFF2 compression produced empty output: {woff2_path}")
                os.chmod(tmp_woff2, output_mode)
                os.replace(tmp_woff2, woff2_path)
                f.write(f"WOFF2 compression completed successfully. File size: {os.path.getsize(woff2_path)} bytes\n")
            except Exception as e:
                f.write(f"CRITICAL ERROR: Failed to compress WOFF2: {str(e)}\n")
                raise
            finally:
                if os.path.exists(tmp_woff2):
                    os.remove(tmp_woff2)
        else:
            f.write("output_woff2 is False, skipping WOFF2 compression.\n")

def codepoint_to_glyph_name(obj, codepoint):
    '''Convert a codepoint to a glyph name in a font.'''
    return obj['cmap'].get(str(codepoint))

def insert_empty_glyph(obj, name):
    '''Insert an empty glyph to a font with the given name.'''
    obj['glyf'][name] = {'advanceWidth': 0,
                         'advanceHeight': 1000, 'verticalOrigin': 880}
    obj['glyph_order'].append(name)

def get_glyph_count(obj):
    '''Get the total numbers of glyph in a font.'''
    return len(obj['glyph_order'])

def build_codepoints_han():
    '''Build a set of codepoints of Han characters to be included.'''
    with open(path.join(HERE, 'cache/code_points_han.txt')) as f:
        s = set()
        for line in f:
            s.add(int(line))
        return s

def build_fill_codepoints(fill_charset):
    '''Build a target codepoint set for proactive fallback filling.'''
    if fill_charset in (None, 'none'):
        return set()
    if fill_charset in ('han', 'hant-common', 'opencc-hant'):
        return build_codepoints_han()
    raise ValueError(f"Unsupported fill charset: {fill_charset}")

def build_codepoints_font(obj):
    '''Build a set of all the codepoints in a font.'''
    return set(map(int, obj['cmap']))

def build_codepoints_non_han():
    '''Build a set of codepoints of the needed non-Han characters in the final font.'''
    return set(chain(
        range(0x0020, 0x00FF + 1),
        range(0x02B0, 0x02FF + 1),
        range(0x2002, 0x203B + 1),
        range(0x2E00, 0x2E7F + 1),
        range(0x2E80, 0x2EFF + 1),
        range(0x3000, 0x301C + 1),
        range(0x3100, 0x312F + 1),
        range(0x3190, 0x31BF + 1),
        range(0xFE10, 0xFE1F + 1),
        range(0xFE30, 0xFE4F + 1),
        range(0xFF01, 0xFF5E + 1),
        range(0xFF5F, 0xFF60 + 1),
        range(0xFF61, 0xFF64 + 1),
    ))

def build_opencc_char_table(config='s2t'):
    entries = []
    
    cache_file = path.join(HERE, f'cache/convert_table_chars_{config}.txt')
    if config == 's2t':
        cache_file = path.join(HERE, 'cache/convert_table_chars.txt')
    elif config == 'twp':
        cache_file = path.join(HERE, 'cache/convert_table_chars_twp.txt')

    if not path.exists(cache_file):
        # Fallback to s2t if config not found
        cache_file = path.join(HERE, 'cache/convert_table_chars.txt')

    with open(cache_file) as f:
        for line in f:
            k, v = line.rstrip('\n').split('\t')
            entries.append((ord(k), ord(v)))

    return entries

def build_opencc_word_table(config='s2t'):
    entries = []
    
    cache_file = path.join(HERE, f'cache/convert_table_words_{config}.txt')
    if config == 's2t':
        cache_file = path.join(HERE, 'cache/convert_table_words.txt')
    elif config == 'twp':
        cache_file = path.join(HERE, 'cache/convert_table_words_twp.txt')

    if not path.exists(cache_file):
        cache_file = path.join(HERE, 'cache/convert_table_words.txt')

    with open(cache_file) as f:
        for line in f:
            k, v = line.rstrip('\n').split('\t')
            codepoints_k = tuple(ord(c) for c in k)
            codepoints_v = tuple(ord(c) for c in v)
            entries.append((codepoints_k, codepoints_v))

    return entries

ISOLATED_VARIANT_GROUPS = (
    ({'發', '発'}, {'髮', '髪'}, {'发'}),
    ({'后'}, {'後'}),
    ({'面'}, {'麪', '麵', '麺', '麫'}),
    ({'臺', '台'}, {'檯', '枱'}, {'颱'}),
    ({'余'}, {'餘', '馀'}),
)


def _split_isolated_variant_group(chars):
    '''Split a variant group so distinct Traditional/Simplified homograph buckets never cross-map.'''
    groups = [list(chars)]
    for buckets in ISOLATED_VARIANT_GROUPS:
        next_groups = []
        all_special = set().union(*buckets)
        for grp in groups:
            present_buckets = [b for b in buckets if any(c in b for c in grp)]
            if len(present_buckets) <= 1:
                next_groups.append(grp)
                continue
            common = [c for c in grp if c not in all_special]
            for bucket in buckets:
                part = [c for c in grp if c in bucket] + common
                if len(part) >= 2:
                    next_groups.append(part)
        groups = next_groups
    return [grp for grp in groups if len(grp) >= 2]


def apply_variants(obj, config='s2t'):
    '''
    Apply variant mappings (heteronyms/variants) to the font's cmap.
    This helps fill gaps where a font might have one form of a character but not another.
    '''
    if config == 't2s':
        return

    variants_files = [path.join(HERE, 'opencc_data/Variants.txt')]
    if config in ('twp', 's2tw'):
        variants_files.append(path.join(HERE, 'opencc_data/Var_tw.txt'))
    elif config == 's2hk':
        variants_files.append(path.join(HERE, 'opencc_data/Var_hk.txt'))

    for vf in variants_files:
        if not path.exists(vf):
            continue
        with open(vf, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.split('#')[0].strip()
                if '\t' not in line:
                    continue
                chars = [c for c in re.split(r'\s+', line) if len(c) == 1]
                if len(chars) < 2:
                    continue

                for group_chars in _split_isolated_variant_group(chars):
                    # Find which of these characters exist in the current font
                    target_glyph = None
                    for c in group_chars:
                        cp_str = str(ord(c))
                        if cp_str in obj['cmap']:
                            target_glyph = obj['cmap'][cp_str]
                            break

                    # If we found a glyph, map all other characters in the variant group to it
                    if target_glyph:
                        for c in group_chars:
                            cp_str = str(ord(c))
                            if cp_str not in obj['cmap']:
                                obj['cmap'][cp_str] = target_glyph
                                if target_glyph not in obj['cmap_rev']:
                                    obj['cmap_rev'][target_glyph] = []
                                obj['cmap_rev'][target_glyph].append(cp_str)

def disassociate_codepoint_and_glyph_name(obj, codepoint, glyph_name):
    del obj['cmap'][codepoint]
    is_only_item = obj['cmap_rev'][glyph_name] == [codepoint]
    if is_only_item:
        del obj['cmap_rev'][glyph_name]
    else:
        obj['cmap_rev'][glyph_name].remove(codepoint)
    return is_only_item

def remove_codepoint(obj, codepoint):
    codepoint = str(codepoint)
    glyph_name = obj['cmap'].get(codepoint)
    if not glyph_name:
        return
    is_only_item = disassociate_codepoint_and_glyph_name(obj, codepoint, glyph_name)
    if is_only_item:
        remove_glyph(obj, glyph_name)

def remove_codepoints(obj, codepoints):
    for codepoint in codepoints:
        remove_codepoint(obj, codepoint)

def remove_associated_codepoints_of_glyph(obj, glyph_name):
    for codepoint in obj['cmap_rev'][glyph_name]:
        del obj['cmap'][codepoint]
    del obj['cmap_rev'][glyph_name]

def remove_glyph(obj, glyph_name):
    try:
        obj['glyph_order'].remove(glyph_name)
    except ValueError:
        pass
    try:
        del obj['glyf'][glyph_name]
    except KeyError:
        pass
    for table in ['hmtx', 'vmtx', 'VORG']:
        if table in obj and glyph_name in obj[table]:
            del obj[table][glyph_name]
    for lookup in get_lookup_values(obj, 'GSUB'):
        if lookup['type'] == 'gsub_single':
            for subtable in lookup['subtables']:
                for k, v in list(subtable.items()):
                    if glyph_name == k or glyph_name == v:
                        del subtable[k]
        elif lookup['type'] == 'gsub_alternate':
            for subtable in lookup['subtables']:
                for k, v in list(subtable.items()):
                    if glyph_name == k or glyph_name in v:
                        del subtable[k]
        elif lookup['type'] == 'gsub_ligature':
            for subtable in lookup['subtables']:
                def predicate(item): return glyph_name not in item['from'] and glyph_name != item['to']
                subtable['substitutions'][:] = filter(predicate, subtable['substitutions'])
    for lookup in get_lookup_values(obj, 'GPOS'):
        if lookup['type'] == 'gpos_single':
            for subtable in lookup['subtables']:
                subtable.pop(glyph_name, None)
        elif lookup['type'] == 'gpos_pair':
            for subtable in lookup['subtables']:
                subtable['first'].pop(glyph_name, None)
                subtable['second'].pop(glyph_name, None)

def get_reachable_glyphs(obj):
    reachable_glyphs = {'.notdef', '.null'}
    for glyph_name in obj['cmap'].values():
        reachable_glyphs.add(glyph_name)
        for lookup in get_lookup_values(obj, 'GSUB'):
            if lookup['type'] == 'gsub_single':
                for subtable in lookup['subtables']:
                    for k, v in subtable.items():
                        if glyph_name == k:
                            reachable_glyphs.add(v)
            elif lookup['type'] == 'gsub_alternate':
                for subtable in lookup['subtables']:
                    for k, vs in subtable.items():
                        if glyph_name == k:
                            reachable_glyphs.update(vs)
            elif lookup['type'] == 'gsub_ligature':
                for subtable in lookup['subtables']:
                    for item in subtable['substitutions']:
                        if glyph_name in item['from']:
                            reachable_glyphs.add(item['to'])
    queue = list(reachable_glyphs)
    while queue:
        glyph_name = queue.pop()
        glyph = obj['glyf'].get(glyph_name)
        if not isinstance(glyph, dict):
            continue
        for ref in glyph.get('references', ()):
            for key in ('glyph', 'name', 'to', 'refGlyph', 'glyphName'):
                ref_name = ref.get(key)
                if isinstance(ref_name, str) and ref_name not in reachable_glyphs:
                    reachable_glyphs.add(ref_name)
                    queue.append(ref_name)
                    break
    return reachable_glyphs

def clean_unused_glyphs(obj):
    reachable_glyphs = get_reachable_glyphs(obj)
    all_glyphs = set(obj['glyph_order'])
    for glyph_name in all_glyphs - reachable_glyphs:
        remove_associated_codepoints_of_glyph(obj, glyph_name)
        remove_glyph(obj, glyph_name)

def get_gsub_feature_tag(feature_key):
    '''Return the 4-character OpenType feature tag for an otfcc feature key.'''
    return feature_key.split('_', 1)[0]

def ensure_gsub_feature_targets(obj, feature_name):
    '''
    Ensure a single feature entry per tag exists in every GSUB language table
    and return the unique list of feature keys that should receive lookups.
    '''
    if 'GSUB' not in obj or not isinstance(obj['GSUB'], dict):
        obj['GSUB'] = {'languages': {'DFLT_dflt': {'features': []}}, 'features': {}, 'lookups': {}, 'lookupOrder': []}
    gsub = obj['GSUB']
    languages = gsub.setdefault('languages', {})
    if not languages:
        languages['DFLT_dflt'] = {'features': []}
    features = gsub.setdefault('features', {})
    gsub.setdefault('lookups', {})
    gsub.setdefault('lookupOrder', [])

    target_keys = []
    seen_targets = set()
    for lang_table in languages.values():
        lang_features = lang_table.setdefault('features', [])
        req_key = lang_table.get('requiredFeature')
        matching = [key for key in lang_features if get_gsub_feature_tag(key) == feature_name]
        if isinstance(req_key, str) and get_gsub_feature_tag(req_key) == feature_name:
            primary_key = req_key
            primary_lookups = features.setdefault(primary_key, [])
            for dup_key in matching:
                if dup_key == primary_key:
                    continue
                for lookup_name in features.get(dup_key, ()):
                    if lookup_name not in primary_lookups:
                        primary_lookups.append(lookup_name)
            if matching:
                dup_set = set(matching)
                lang_features[:] = [key for key in lang_features if key not in dup_set]
        elif not matching:
            features.setdefault(feature_name, [])
            lang_features.append(feature_name)
            primary_key = feature_name
        else:
            primary_key = matching[0]
            primary_lookups = features.setdefault(primary_key, [])
            for dup_key in matching[1:]:
                for lookup_name in features.get(dup_key, ()):
                    if lookup_name not in primary_lookups:
                        primary_lookups.append(lookup_name)
            if len(matching) > 1:
                dup_set = set(matching[1:])
                lang_features[:] = [key for key in lang_features if key not in dup_set]
        if primary_key not in seen_targets:
            seen_targets.add(primary_key)
            target_keys.append(primary_key)
    return target_keys

def insert_empty_feature(obj, feature_name):
    ensure_gsub_feature_targets(obj, feature_name)

def insert_empty_features(obj, feature_names):
    for feature_name in feature_names:
        insert_empty_feature(obj, feature_name)

def _attach_gsub_lookup(obj, feature_names, lookup_name, lookup_def):
    '''Attach a GSUB lookup to existing/created feature targets without duplicating feature tags.'''
    for feature_name in feature_names:
        for feature_key in ensure_gsub_feature_targets(obj, feature_name):
            feature_lookups = obj['GSUB']['features'].setdefault(feature_key, [])
            if lookup_name not in feature_lookups:
                feature_lookups.append(lookup_name)
    obj['GSUB']['lookups'][lookup_name] = lookup_def
    lookup_order = obj['GSUB'].setdefault('lookupOrder', [])
    if lookup_name in lookup_order:
        lookup_order.remove(lookup_name)
    lookup_order.append(lookup_name)

def create_word2pseu_table(obj, feature_names, conversions):
    def conversion_item_len(conversion_item): return len(conversion_item[0])
    subtables = [{'substitutions': [{'from': glyph_names_k, 'to': pseudo_glyph_name} for glyph_names_k, pseudo_glyph_name in subtable]}
                 for subtable in grouper2(conversions, key=conversion_item_len)]
    _attach_gsub_lookup(obj, feature_names, 'word2pseu', {
        'type': 'gsub_ligature',
        'flags': {},
        'subtables': subtables
    })

def create_char2char_table(obj, feature_names, conversions):
    subtables = [{k: v for k, v in subtable}
                 for subtable in grouper(conversions)]
    _attach_gsub_lookup(obj, feature_names, 'char2char', {
        'type': 'gsub_single',
        'flags': {},
        'subtables': subtables
    })

def create_pseu2word_table(obj, feature_names, conversions):
    def conversion_item_len(conversion_item): return len(conversion_item[1])
    subtables = [{k: v for k, v in subtable}
                 for subtable in grouper2(conversions, key=conversion_item_len)]
    _attach_gsub_lookup(obj, feature_names, 'pseu2word', {
        'type': 'gsub_multiple',
        'flags': {},
        'subtables': subtables
    })

def get_name_record_strings(obj, name_ids, language_id=None):
    values = []
    for item in obj['name']:
        if item.get('nameID') in name_ids and (language_id is None or item.get('languageID') == language_id):
            values.append(item.get('nameString', ''))
    return [value for value in values if value]

def upsert_name_record(obj, name_id, name_string, language_id=1028, platform_id=3, encoding_id=1):
    for item in obj['name']:
        if item.get('nameID') == name_id and item.get('languageID') == language_id and item.get('platformID') == platform_id and item.get('encodingID') == encoding_id:
            item['nameString'] = name_string
            return
    obj['name'].append({
        'platformID': platform_id,
        'encodingID': encoding_id,
        'languageID': language_id,
        'nameID': name_id,
        'nameString': name_string,
    })

def build_zh_tw_family_name(font_name):
    if re.search(r'[\u3400-\u9fff\uf900-\ufaff]', font_name):
        return font_name
    if re.search(r'(^| )TC($| )', font_name):
        return re.sub(r'(^| )TC($| )', lambda m: f"{m.group(1)}繁中{m.group(2)}", font_name).strip()
    return f"{font_name} 繁中"

def build_ascii_family_name(font_name):
    ascii_name = re.sub(r'[^A-Za-z0-9 -]', '', font_name).strip()
    return ascii_name or "OpenCC TC"

def build_ascii_postscript_name(font_name):
    ascii_name = re.sub(r'[^A-Za-z0-9-]', '', font_name.replace(" ", ""))
    return ascii_name or "TC"

def encode_legacy_name_string(name_string):
    return base64.b64encode(name_string.encode('ascii')).decode('ascii')

def decode_legacy_name_string(name_string):
    try:
        return base64.b64decode(name_string).decode('ascii')
    except Exception:
        return name_string

def ensure_zh_tw_name_records(obj, fallback_family_name=None):
    family_candidates = get_name_record_strings(obj, (16,), 1028) or \
                        get_name_record_strings(obj, (16,), 1033) or \
                        get_name_record_strings(obj, (1,), 1028) or \
                        get_name_record_strings(obj, (1,), 1033) or \
                        get_name_record_strings(obj, (16, 1))
    style_candidates = get_name_record_strings(obj, (17,), 1028) or \
                       get_name_record_strings(obj, (17,), 1033) or \
                       get_name_record_strings(obj, (2,), 1028) or \
                       get_name_record_strings(obj, (2,), 1033) or \
                       get_name_record_strings(obj, (17, 2))
    version_candidates = get_name_record_strings(obj, (5,), 1028) or \
                         get_name_record_strings(obj, (5,), 1033) or \
                         get_name_record_strings(obj, (5,), 2052) or \
                         get_name_record_strings(obj, (5,))
    postscript_candidates = get_name_record_strings(obj, (6,), 1028) or \
                            get_name_record_strings(obj, (6,), 1033) or \
                            get_name_record_strings(obj, (6,), 2052) or \
                            get_name_record_strings(obj, (6,))
    unique_candidates = get_name_record_strings(obj, (3,), 1028) or \
                        get_name_record_strings(obj, (3,), 1033) or \
                        get_name_record_strings(obj, (3,), 2052) or \
                        get_name_record_strings(obj, (3,))

    family_name = family_candidates[0] if family_candidates else (fallback_family_name or "OpenCC 繁中")
    style_name = style_candidates[0] if style_candidates else "Regular"
    family_name_zh_tw = build_zh_tw_family_name(family_name)
    full_name_zh_tw = family_name_zh_tw if style_name == "Regular" else f"{family_name_zh_tw} {style_name}"
    version_name = version_candidates[0] if version_candidates else "Version 1.000"
    postscript_name = postscript_candidates[0] if postscript_candidates else build_ascii_postscript_name(family_name)
    unique_name = unique_candidates[0] if unique_candidates else f"1.000;OpenCC;{family_name_zh_tw};{date.today().year}"

    upsert_name_record(obj, 1, family_name_zh_tw, language_id=1028)
    upsert_name_record(obj, 2, style_name, language_id=1028)
    upsert_name_record(obj, 3, unique_name, language_id=1028)
    upsert_name_record(obj, 4, full_name_zh_tw, language_id=1028)
    upsert_name_record(obj, 5, version_name, language_id=1028)
    upsert_name_record(obj, 6, postscript_name, language_id=1028)
    if get_name_record_strings(obj, (16,)):
        upsert_name_record(obj, 16, family_name_zh_tw, language_id=1028)
    if get_name_record_strings(obj, (17,)):
        upsert_name_record(obj, 17, style_name, language_id=1028)

def modify_metadata(obj, name_header_file=None, font_version=None, font_name=None, kobo_mode=False):
    if name_header_file and str(name_header_file).endswith('.json'):
        names = obj.get('name', ())
        style = next(
            (item.get('nameString') for item in names if item.get('nameID') == 17 and item.get('nameString')),
            None,
        ) or next(
            (item.get('nameString') for item in names if item.get('nameID') == 2 and item.get('nameString')),
            'Regular',
        )
        today = date.today().strftime('%b %d, %Y')
        if font_version is not None:
            name_header = build_name_header(name_header_file, style, str(font_version), today)
        else:
            name_header = build_name_header(name_header_file, style, "1.0", today)
        obj['name'] = name_header
    else:
        original_families = list(set(item['nameString'] for item in obj['name'] if item['nameID'] in (1, 16)))
        original_families.sort(key=len, reverse=True)
        original_postscript_names = []
        for item in obj['name']:
            if item.get('nameID') != 6:
                continue
            value = item.get('nameString', '')
            if item.get('platformID') == 1 and item.get('encodingID', item.get('platEncID')) != 0:
                value = decode_legacy_name_string(value)
            original_postscript_names.append(value)
        original_postscript_names = list(set(original_postscript_names))
        if not font_name:
            font_name = f"{original_families[0]} TC" if original_families else "OpenCC TC"
        ascii_font_name = build_ascii_family_name(font_name)
        safe_font_name_ps = build_ascii_postscript_name(font_name)
        for item in obj['name']:
            platform_id = item.get('platformID')
            encoding_id = item.get('encodingID', item.get('platEncID'))
            name_id = item.get('nameID')
            if platform_id == 1 and encoding_id != 0:
                if name_id in (1, 4, 16):
                    item['nameString'] = encode_legacy_name_string(ascii_font_name)
                    continue
                if name_id == 3:
                    unique_id = decode_legacy_name_string(item.get('nameString', ''))
                    for original_ps_name in original_postscript_names:
                        if original_ps_name and original_ps_name in unique_id:
                            unique_id = unique_id.replace(original_ps_name, safe_font_name_ps)
                    item['nameString'] = encode_legacy_name_string(unique_id)
                    continue
                if name_id == 6:
                    item['nameString'] = encode_legacy_name_string(safe_font_name_ps)
                    continue
            for orig_fam in original_families:
                orig_fam_ps = orig_fam.replace(" ", "")
                if item['nameID'] in (1, 3, 4, 16):
                    if orig_fam in item['nameString']:
                        replacement_name = font_name
                        if item.get('platformID') == 1:
                            replacement_name = ascii_font_name
                        item['nameString'] = item['nameString'].replace(orig_fam, replacement_name)
                elif item['nameID'] == 6:
                    replacement_ps_name = safe_font_name_ps if item.get('platformID') == 1 else safe_font_name_ps
                    if orig_fam_ps in item['nameString']:
                        item['nameString'] = item['nameString'].replace(orig_fam_ps, replacement_ps_name)
                    elif orig_fam in item['nameString']:
                        item['nameString'] = item['nameString'].replace(orig_fam, replacement_ps_name).replace(" ", "-")
        if not kobo_mode:
            ensure_zh_tw_name_records(obj, fallback_family_name=font_name)
    if name_header_file and str(name_header_file).endswith('.json'):
        if not kobo_mode:
            ensure_zh_tw_name_records(obj, fallback_family_name=font_name)
    if kobo_mode:
        apply_kobo_compatibility(obj)

    if font_version is not None:
        if not math.isfinite(font_version) or font_version < 0 or font_version > 32767.999:
            raise ValueError(f"無效的 font_version：{font_version}（必須為 0 至 32767.999 的有限數值）")
        obj['head']['fontRevision'] = font_version

def apply_kobo_compatibility(obj):
    '''
    Enforce strict naming rules for Kobo eReaders:
    - Family name should contain no spaces and ideally be ASCII.
    - Remove non-English/non-ASCII name records to prevent Kobo from picking them unpredictably.
    '''
    # Remove any existing Chinese/Taiwanese name records (languageID 1028 or 2052 or platform 1 language 2, 25, 53)
    # just to ensure Kobo relies purely on the English records.
    # Also strip spaces from family names in English records.
    new_names = []
    for item in obj.get('name', []):
        lang_id = item.get('languageID')
        plat_id = item.get('platformID')
        # Filter out Mac Traditional Chinese (plat 1, lang 2), Windows zh-TW (plat 3, lang 1028), Windows zh-CN (plat 3, lang 2052)
        if (plat_id == 3 and lang_id in (1028, 2052, 3076, 4100, 5124)) or (plat_id == 1 and lang_id in (2, 25, 53)):
            continue
            
        name_str = item.get('nameString', '')
        # Only keep strictly ASCII name strings to be absolutely safe for Kobo
        if not all(ord(c) < 128 for c in name_str):
            continue

        name_id = item.get('nameID')
        if name_id in (1, 16):
            # Family Name: Remove spaces
            item['nameString'] = name_str.replace(" ", "")
        elif name_id in (3, 4, 6):
            # Unique ID, Full Name, PostScript Name: Replace spaces with hyphens
            item['nameString'] = name_str.replace(" ", "-")
            
        new_names.append(item)
        
    obj['name'] = new_names


def build_name_header(name_header_file, style, version, date):
    with open(name_header_file) as f:
        name_header = json.load(f)
    for item in name_header:
        item['nameString'] = item['nameString'] \
            .replace('<Typographic Subfamily Name>', style) \
            .replace('<Version>', version) \
            .replace('<Date>', date)
    return name_header

def apply_force_vertical(obj):
    if 'GSUB' not in obj or 'features' not in obj['GSUB'] or 'lookups' not in obj['GSUB']:
        return
    vert_lookups = []
    for feature_key, feature in obj['GSUB']['features'].items():
        if get_gsub_feature_tag(feature_key).strip() in ('vert', 'vrt2'):
            if isinstance(feature, list):
                vert_lookups.extend(feature)
            elif isinstance(feature, dict):
                vert_lookups.extend(feature.get('lookups', ()))
    if not vert_lookups:
        return
    mapping = {}
    for lookup_id in vert_lookups:
        lookup = obj['GSUB']['lookups'].get(lookup_id)
        if not lookup or lookup['type'] != 'gsub_single':
            continue
        for subtable in lookup['subtables']:
            mapping.update(subtable)
    if not mapping:
        return
    for codepoint, glyph_name in list(obj['cmap'].items()):
        if glyph_name in mapping:
            vertical_glyph = mapping[glyph_name]
            obj['cmap'][codepoint] = vertical_glyph
            if glyph_name in obj['cmap_rev'] and codepoint in obj['cmap_rev'][glyph_name]:
                obj['cmap_rev'][glyph_name].remove(codepoint)
                if not obj['cmap_rev'][glyph_name]:
                    del obj['cmap_rev'][glyph_name]
            if vertical_glyph not in obj['cmap_rev']:
                obj['cmap_rev'][vertical_glyph] = []
            if codepoint not in obj['cmap_rev'][vertical_glyph]:
                obj['cmap_rev'][vertical_glyph].append(codepoint)

def clone_fallback_glyph(primary_obj, fallback_obj, glyph_name, cloned_map):
    '''
    Recursively clone a glyph from fallback into primary, including
    referenced composite glyph dependencies.
    '''
    if glyph_name in cloned_map:
        return cloned_map[glyph_name]
    if glyph_name not in fallback_obj['glyf']:
        return None

    new_glyph_name = glyph_name
    if new_glyph_name in primary_obj['glyf']:
        suffix = 1
        while f"fallback_{glyph_name}_{suffix}" in primary_obj['glyf']:
            suffix += 1
        new_glyph_name = f"fallback_{glyph_name}_{suffix}"

    glyph_copy = copy.deepcopy(fallback_obj['glyf'][glyph_name])
    cloned_map[glyph_name] = new_glyph_name

    for ref in glyph_copy.get('references', ()):
        ref_name = None
        ref_key = None
        for key in ('glyph', 'name', 'to', 'refGlyph', 'glyphName'):
            value = ref.get(key)
            if isinstance(value, str):
                ref_name = value
                ref_key = key
                break
        if not ref_name:
            continue
        cloned_ref_name = clone_fallback_glyph(primary_obj, fallback_obj, ref_name, cloned_map)
        if cloned_ref_name and ref_key:
            ref[ref_key] = cloned_ref_name

    primary_obj['glyf'][new_glyph_name] = glyph_copy
    primary_obj['glyph_order'].append(new_glyph_name)

    for table in ['hmtx', 'vmtx', 'VORG']:
        if table in fallback_obj and glyph_name in fallback_obj[table]:
            if table not in primary_obj:
                primary_obj[table] = {}
            primary_obj[table][new_glyph_name] = copy.deepcopy(fallback_obj[table][glyph_name])

    return new_glyph_name

def merge_fallback_glyphs(primary_obj, fallback_obj, missing_codepoints):
    '''Merge missing glyphs from fallback font into primary font.'''
    merged_codepoints = set()
    cloned_map = {}

    for cp in missing_codepoints:
        cp_str = str(cp)
        if cp_str not in fallback_obj['cmap']:
            continue

        source_glyph_name = fallback_obj['cmap'][cp_str]
        cloned_glyph_name = clone_fallback_glyph(primary_obj, fallback_obj, source_glyph_name, cloned_map)
        if not cloned_glyph_name:
            continue

        primary_obj['cmap'][cp_str] = cloned_glyph_name
        if cloned_glyph_name not in primary_obj['cmap_rev']:
            primary_obj['cmap_rev'][cloned_glyph_name] = []
        if cp_str not in primary_obj['cmap_rev'][cloned_glyph_name]:
            primary_obj['cmap_rev'][cloned_glyph_name].append(cp_str)
        merged_codepoints.add(cp)

    return merged_codepoints

def build_missing_codepoints_from_fallback(primary_obj, fallback_obj):
    '''Return all codepoints present in fallback but missing from primary.'''
    primary_codepoints = build_codepoints_font(primary_obj)
    fallback_codepoints = build_codepoints_font(fallback_obj)
    return sorted(fallback_codepoints - primary_codepoints)

def build_font(input_file, output_file, name_header_file=None, font_version=None, ttc_index=None, config='s2t', fallback_font=None, no_punc=False, force_vertical=False, font_name=None, twp=False, output_woff2=False, merge_mode='opencc', fill_charset='none', kobo_mode=False):
    # Handle legacy twp flag if passed as boolean
    if twp and config == 's2t':
        config = 'twp'
        
    font = load_font(input_file, ttc_index=ttc_index)
    
    fallback_font_obj = None
    merged_fallback_cps = set()
    if fallback_font:
        print(f"Loading fallback font: {fallback_font}")
        fallback_font_obj = load_font(fallback_font)
    if fill_charset != 'none' and not fallback_font_obj:
        raise ValueError("fill_charset 需要搭配 fallback_font，否則無法主動補字。")

    codepoints_font = build_codepoints_font(font)

    # 1. Proactive fallback filling
    fill_codepoints = build_fill_codepoints(fill_charset)
    if fallback_font_obj and fill_codepoints:
        missing_cps = sorted(cp for cp in fill_codepoints if cp not in codepoints_font and str(cp) in fallback_font_obj['cmap'])
        if missing_cps:
            print(f"Pre-filling {len(missing_cps)} glyphs from fallback charset '{fill_charset}'...")
            merged_fallback_cps |= merge_fallback_glyphs(font, fallback_font_obj, missing_cps)
            codepoints_font = build_codepoints_font(font)

    if fallback_font_obj and merge_mode == 'universal':
        missing_cps = build_missing_codepoints_from_fallback(font, fallback_font_obj)
        if missing_cps:
            print(f"Universally merging {len(missing_cps)} glyphs from fallback font...")
            merged_fallback_cps |= merge_fallback_glyphs(font, fallback_font_obj, missing_cps)
            codepoints_font = build_codepoints_font(font)
    
    # 2. Build conversion tables (Permissive - all potential conversions)
    entries_char_all = build_opencc_char_table(config=config)
    entries_word_all = build_opencc_word_table(config=config)

    # 3. Perform merging for missing characters needed for conversion
    if fallback_font_obj and merge_mode != 'universal':
        needed_cps = set()
        for k, v in entries_char_all: needed_cps.add(v)
        for ks, vs in entries_word_all: 
            for v in vs: needed_cps.add(v)
        
        missing_cps = [cp for cp in needed_cps if cp not in codepoints_font]
        if missing_cps:
            print(f"Merging {len(missing_cps)} glyphs from fallback font for conversion targets...")
            merged_fallback_cps |= merge_fallback_glyphs(font, fallback_font_obj, missing_cps)
            codepoints_font = build_codepoints_font(font)

    # 4. Apply variant fallbacks only after fallback-font merging so real glyphs take priority
    apply_variants(font, config=config)
    codepoints_font = build_codepoints_font(font)

    # 5. Filter tables to what's actually possible
    # A conversion is possible if:
    #   - For single char: target 'v' exists in font (or was merged)
    #   - For words: all targets 'vs' exist in font (or were merged)
    
    final_entries_char = []
    for k, v in entries_char_all:
        if v in codepoints_font:
            final_entries_char.append((k, v))
            
    final_entries_word = []
    for ks, vs in entries_word_all:
        if all(v in codepoints_font for v in vs):
            final_entries_word.append((ks, vs))

    if no_punc:
        codepoints_non_han = build_codepoints_non_han()
        final_entries_char = [(k, v) for k, v in final_entries_char if k not in codepoints_non_han]
        final_entries_word = [(ks, vs) for ks, vs in final_entries_word if not any(k in codepoints_non_han for k in ks)]

    if force_vertical:
        apply_force_vertical(font)

    # 6. Apply single-character conversions via cmap filling (Kindle friendly)
    char2char_table = []
    for codepoint_k, codepoint_v in final_entries_char:
        glyph_name_v = codepoint_to_glyph_name(font, codepoint_v)
        if not glyph_name_v: continue
        
        cp_k_str = str(codepoint_k)
        if cp_k_str not in font['cmap']:
            font['cmap'][cp_k_str] = glyph_name_v
            if glyph_name_v not in font['cmap_rev']:
                font['cmap_rev'][glyph_name_v] = []
            font['cmap_rev'][glyph_name_v].append(cp_k_str)
        else:
            glyph_name_k = codepoint_to_glyph_name(font, codepoint_k)
            if glyph_name_k != glyph_name_v:
                char2char_table.append((glyph_name_k, glyph_name_v))

    # 7. Auto-subset only when full font + OpenCC words would exceed OpenType 65,535 limit
    current_glyph_count = get_glyph_count(font)
    needed_word_glyphs = len(final_entries_word)
    if merge_mode != 'universal' and (current_glyph_count + needed_word_glyphs) > MAX_GLYPH_COUNT:
        opencc_required_cps = set()
        for k, v in final_entries_char:
            opencc_required_cps.add(k)
            opencc_required_cps.add(v)
        for ks, vs in final_entries_word:
            opencc_required_cps.update(ks)
            opencc_required_cps.update(vs)
        print(
            f"Glyph count + OpenCC words ({current_glyph_count} + {needed_word_glyphs} > {MAX_GLYPH_COUNT}); "
            "subsetting unused glyphs outside OpenCC/Han/non-Han sets..."
        )
        codepoints_font_now = build_codepoints_font(font)
        codepoints_final = (
            ((build_codepoints_non_han() | build_codepoints_han() | opencc_required_cps) & codepoints_font_now)
            | merged_fallback_cps
        )
        remove_codepoints(font, codepoints_font_now - codepoints_final)
        clean_unused_glyphs(font)
        current_glyph_count = get_glyph_count(font)

    word2pseu_table = []
    pseu2word_table = []
    seen_word_glyphs = set()
    word_substitutions = []

    for codepoints_k, codepoints_v in final_entries_word:
        glyph_names_k = [codepoint_to_glyph_name(font, codepoint) for codepoint in codepoints_k]
        glyph_names_v = [codepoint_to_glyph_name(font, codepoint) for codepoint in codepoints_v]

        # Skip if any glyph name is missing
        if None in glyph_names_k or None in glyph_names_v:
            continue

        glyph_key = tuple(glyph_names_k)
        if glyph_key in seen_word_glyphs:
            continue
        seen_word_glyphs.add(glyph_key)
        word_substitutions.append((glyph_names_k, glyph_names_v))

    needed_word_glyphs = len(word_substitutions)
    if (current_glyph_count + needed_word_glyphs) > MAX_GLYPH_COUNT:
        message = (
            f"Glyph limit exceeded: {current_glyph_count} + {needed_word_glyphs} > {MAX_GLYPH_COUNT}. "
            "Too many phrase substitutions or fallback glyphs."
        )
        if merge_mode == 'universal':
            message += (
                " 當前使用 universal 補字模式時，來源字庫 + fallback 全量 codepoints + OpenCC 詞彙規則總量超過 OpenType glyph 上限。"
                " 請改用 merge_mode='opencc'，或關閉/縮小 fill_charset。"
            )
        raise ValueError(message)

    # 8. Apply word/phrase conversions via GSUB ligatures
    for glyph_names_k, glyph_names_v in word_substitutions:
        pseudo_idx = len(word2pseu_table)
        pseudo_glyph_name = 'pseu%X' % pseudo_idx
        while pseudo_glyph_name in font['glyf']:
            pseudo_idx += 1
            pseudo_glyph_name = 'pseu%X' % pseudo_idx
        insert_empty_glyph(font, pseudo_glyph_name)
        word2pseu_table.append((glyph_names_k, pseudo_glyph_name))
        pseu2word_table.append((pseudo_glyph_name, glyph_names_v))

    # Kindle-compatible tags
    feature_names = ['liga', 'rlig', 'ccmp']
    insert_empty_features(font, feature_names)
    if word2pseu_table:
        create_word2pseu_table(font, feature_names, word2pseu_table)
    if char2char_table:
        create_char2char_table(font, feature_names, char2char_table)
    if pseu2word_table:
        create_pseu2word_table(font, feature_names, pseu2word_table)

    modify_metadata(font, name_header_file, font_version, font_name=font_name, kobo_mode=kobo_mode)
    save_font(font, output_file, output_woff2=output_woff2)
