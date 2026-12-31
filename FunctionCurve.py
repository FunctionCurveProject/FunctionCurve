# -*- coding: utf-8 -*-
"""
FunctionCurve v2.20.2 - Autodesk Fusion アドイン
波形プリセット (サイン/矩形/三角/のこぎり など) と数式からスケッチ曲線を作成する。

長さの単位は mm。表示文言は i18n.json (日本語/英語/中国語/韓国語/フランス語/イタリア語/ロシア語)。
"""
import adsk.core
import adsk.fusion
import traceback
import math
import os
import json
import threading
import time
import uuid

CMD_ID = 'FunctionCurve_cmd'
EVT_REOPEN = 'FunctionCurve_reopen'
EVT_CG = 'FunctionCurve_preview_lines'
EVT_SIZE = 'FunctionCurve_dialog_size'
ATTR_GROUP = 'FunctionCurve'
WORKSPACE_ID = 'FusionSolidEnvironment'
PANEL_IDS = ['SolidCreatePanel', 'SketchCreatePanel']

ADDIN_DIR = os.path.dirname(os.path.abspath(__file__))
RES_DIR = os.path.join(ADDIN_DIR, 'resources')
SETTINGS_PATH = os.path.join(ADDIN_DIR, 'settings.json')
I18N_PATH = os.path.join(ADDIN_DIR, 'i18n.json')
MANIFEST_PATH = os.path.join(ADDIN_DIR, 'FunctionCurve.manifest')
ABOUT_PATH = os.path.join(ADDIN_DIR, 'about.json')
LICENSE_PATH = os.path.join(ADDIN_DIR, 'LICENSE.txt')
NOTICE_PATH = os.path.join(ADDIN_DIR, 'NOTICE.txt')   # 注意事項 (無保証・免責・商標)
HELP_DIR = os.path.join(ADDIN_DIR, 'help')   # ヘルプ (help/index_<言語>.html か help/index.html。なければ README.md)
LOG_PATH = os.path.join(ADDIN_DIR, 'log.txt')

HISTORY_MAX = 30
MAX_POINTS = 20000
TWO_PI = 2 * math.pi

_app = None
_ui = None
_handlers = []
_inp = {}             # id -> CommandInput (ダイアログ表示中のみ有効)
_loading = False      # 値をまとめて書き込んでいる間は inputChanged を無視する
_preview_snap = None  # 「プレビューを更新」を押した時点の設定。今の設定と同じときだけ描く
_drawn_state = None   # 最後に描いた設定 (確定時に履歴へ保存)
_store = None
_edit = None          # 既存曲線の編集中: {'gid', 'sketch', 'state'}
_reopen_edit = None   # 言語切替で開き直すときに編集状態を引き継ぐ
_preset_key = 'sine'  # 波形ボタンで選んでいる波形
_fav_auto = True      # お気に入り名が自動の名前のままか (自分で入力したら False)

# ================================================================ 多言語

LANGS = [('auto', None), ('ja', '日本語'), ('en', 'English'), ('zh', '中文（简体）'),
         ('ko', '한국어'), ('fr', 'Français'), ('it', 'Italiano'), ('ru', 'Русский')]
LANG_CODES = [c for c, _ in LANGS[1:]]

try:
    with open(I18N_PATH, 'r', encoding='utf-8') as _f:
        _STR = json.load(_f)
except Exception:
    _STR = {}

_lang = 'ja'


def T(key, *args):
    d = _STR.get(key) or {}
    s = d.get(_lang) or d.get('en') or d.get('ja') or key
    return s.format(*args) if args else s


def log(msg):
    """動作とエラーを log.txt に書き出す (不具合の調査用。200 KB を超えたら古い分を捨てる)。"""
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 200000:
            with open(LOG_PATH, 'r', encoding='utf-8', errors='ignore') as f:
                keep = f.read()[-100000:]
            with open(LOG_PATH, 'w', encoding='utf-8') as f:
                f.write(keep)
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write('{} {}\n'.format(time.strftime('%Y-%m-%d %H:%M:%S'), msg))
    except Exception:
        pass


def log_exc(where):
    log('ERROR in {}:\n{}'.format(where, traceback.format_exc()))


def fusion_lang():
    """Fusion の表示言語を i18n のコードに変換 (対応外は英語)。"""
    try:
        cur = _app.preferences.generalPreferences.userLanguage
        UL = adsk.core.UserLanguages
        for name, code in [('JapaneseLanguage', 'ja'), ('EnglishLanguage', 'en'),
                           ('ChineseSimplifiedLanguage', 'zh'), ('KoreanLanguage', 'ko'),
                           ('FrenchLanguage', 'fr'), ('ItalianLanguage', 'it'),
                           ('RussianLanguage', 'ru')]:
            if hasattr(UL, name) and cur == getattr(UL, name):
                return code
    except Exception:
        pass
    return 'en'


def apply_lang(store):
    global _lang
    code = (store or {}).get('lang', 'auto')
    _lang = code if code in LANG_CODES else fusion_lang()


# ================================================================ 定義 (キーの並び = 画面の並び)

PRESET_KEYS = ['sine', 'square', 'trapezoid', 'rsquare', 'triangle', 'rtriangle', 'saw', 'rsaw',
               'fullrect', 'halfrect', 'damped', 'cycloid', 'involute', 'custom',
               'chirp', 'mod', 'spiral', 'clothoid', 'superellipse',
               'curve3d', 'combo', 'classic', 'indus']   # 追加分は末尾 (保存済みの設定と互換)
CUSTOM_LIKE = ('custom', 'curve3d')   # 式で描くもの。curve3d はカスタム式の 3D パラメトリックを直接開くボタン
CURVE_PRESETS = ('cycloid', 'involute', 'spiral', 'clothoid', 'superellipse', 'classic', 'indus')   # 波形の寸法の欄を使わない、専用の欄を持つ曲線
SWEEP_KEYS = ('chirp', 'mod')                    # 周期が場所で変わる波形 (位相の式で作る)
# ボタンの表の並び (行の見出しキー, [プリセットキー, ...])。並びはこの表だけで決める
# (配置を変えるときは、ここだけを書き換えればよい)
BUTTON_ROWS = [
    ('row_waves', ['sine', 'square', 'trapezoid', 'rsquare', 'triangle', 'rtriangle', 'saw', 'rsaw',
                   'fullrect', 'halfrect', 'damped', 'chirp', 'mod', 'combo']),
    ('row_curves', ['cycloid', 'involute', 'spiral', 'clothoid', 'superellipse', 'classic', 'indus', 'curve3d', 'custom']),
]
CHIRP_KEYS = ['lin', 'exp']
# 合成波 (成分 2〜3 個の足し算・掛け算)
COMBO_OPS = ['sum', 'prod']
COMBO_WAVES = ['sine', 'square', 'triangle', 'saw']
COMBO_N = 3
# 定番曲線 (種類ごとに使う欄と、選んだときに入れる代表的な値)
CLASSIC_KEYS = ['rose', 'liss2d', 'cardioid', 'limacon', 'astroid', 'lemniscate', 'nephroid']
CLASSIC_FIELDS = ('ck_a', 'ck_b', 'ck_n', 'ck_d', 'ck_ph')
# 工業曲線 (カム変位曲線・ラック歯形・ねじ山断面)
INDUS_KEYS = ['cam', 'rack', 'thread']
CAM_LAWS = ['shm', 'cycloid', 'mtrap', 'msine']
CAM_PATS = ['rise', 'rdr']
THREAD_TYPES = ['metric', 'trap']
THREAD_SIDES = ['ext', 'int']
INDUS_FIELDS = ('ik_law', 'ik_pat', 'ik_h', 'ik_L', 'ik_rise', 'ik_dwell', 'ik_count',
                'ik_m', 'ik_z', 'ik_pa', 'ik_thr', 'ik_side', 'ik_p', 'ik_n', 'ik_t')
INDUS_USE = {'cam': ('ik_law', 'ik_pat', 'ik_h', 'ik_L', 'ik_rise', 'ik_dwell', 'ik_count'),
             'rack': ('ik_m', 'ik_z', 'ik_pa', 'ik_t'),
             'thread': ('ik_thr', 'ik_side', 'ik_p', 'ik_n', 'ik_t')}
INDUS_DEF = {'cam': {'ik_h': '20 mm', 'ik_L': '100 mm', 'ik_rise': '40', 'ik_dwell': '20', 'ik_count': '60'},
             'rack': {'ik_m': '2 mm', 'ik_z': '5', 'ik_pa': '20 deg', 'ik_t': '5 mm'},
             'thread': {'ik_p': '1.5 mm', 'ik_n': '5', 'ik_t': '3 mm'}}
CLASSIC_USE = {'rose': ('ck_a', 'ck_n', 'ck_d'), 'liss2d': ('ck_a', 'ck_b', 'ck_n', 'ck_d', 'ck_ph'),
               'cardioid': ('ck_a',), 'limacon': ('ck_a', 'ck_b'), 'astroid': ('ck_a',),
               'lemniscate': ('ck_a',), 'nephroid': ('ck_a',)}
CLASSIC_DEF = {'rose': {'ck_a': '20 mm', 'ck_n': '5', 'ck_d': '1'},
               'liss2d': {'ck_a': '20 mm', 'ck_b': '20 mm', 'ck_n': '3', 'ck_d': '2', 'ck_ph': '90 deg'},
               'cardioid': {'ck_a': '10 mm'}, 'limacon': {'ck_a': '20 mm', 'ck_b': '10 mm'},
               'astroid': {'ck_a': '20 mm'}, 'lemniscate': {'ck_a': '25 mm'}, 'nephroid': {'ck_a': '5 mm'}}
COMBO_KEYS = tuple('combo_{}{}'.format(f, j) for j in range(1, COMBO_N + 1) for f in ('w', 'a', 'p', 'ph'))
MOD_KEYS = ['am', 'fm']
SPIRAL_KEYS = ['arch', 'log', 'helix']
CLOTHOID_KEYS = ['one', 's']
# 3D 曲線のサンプル式 (選ぶと式・範囲・点数・閉じるかを入れる。最初の項目は「選ぶ」の見出し)
SAMPLE3D = {
    'helix': ('20*cos(t)', '20*sin(t)', '5*t/pi', '0', '6*pi', 200, False),
    'cone': ('(5+20*t/(6*pi))*cos(t)', '(5+20*t/(6*pi))*sin(t)', '4*t/pi', '0', '6*pi', 200, False),
    'saddle': ('20*cos(t)', '20*sin(t)', '8*sin(2*t)', '0', '2*pi', 120, True),
    'knot': ('(20+8*cos(3*t))*cos(2*t)', '(20+8*cos(3*t))*sin(2*t)', '8*sin(3*t)', '0', '2*pi', 200, True),
    'liss3d': ('20*sin(3*t)', '20*sin(2*t)', '20*sin(5*t+pi/4)', '0', '2*pi', 240, True),
    'sphere': ('20*sin(t)*cos(10*t)', '20*sin(t)*sin(10*t)', '20*cos(t)', '0', 'pi', 300, False),
}
SAMPLE3D_KEYS = ['pick'] + list(SAMPLE3D)
# 3D の式の入れ替えボタン (ボタンの id, ボタンの文字, 入れ替え後の (x, y, z) が元のどの式か)
SWAP3D = [('sw_xy', 'X↔Y', (1, 0, 2)), ('sw_yz', 'Y↔Z', (0, 2, 1)),
          ('sw_zx', 'Z↔X', (2, 1, 0)), ('sw_cyc', 'X→Y→Z', (2, 0, 1))]
SWAP3D_IDS = tuple(b for b, _, _ in SWAP3D)
ROT3D_KEYS = ('rot3_x', 'rot3_y', 'rot3_z')   # 3D 曲線の回転 (X → Y → Z の順にかける)
# 3D 回転のステップボタン (ボタンの id → (角度の欄, 向き))。1 回で回す角度は設定タブで変える
ROT3D_BTNS = dict(('r3_{}_{}'.format(a, m), ('rot3_' + a, -1 if m == 'm' else 1)) for a in 'xyz' for m in 'mp')
ROT3D_STEP_MIN, ROT3D_STEP_MAX, ROT3D_STEP_DEF = 1, 90, 15
CYC_KEYS = ['cycloid', 'trochoid', 'epi', 'hypo']
CYC_SIZE_KEYS = ['radius', 'scaled']
INV_KEYS = ['curve', 'gear']
GEAR_DIR_KEYS = ['one', 'sym']
ROUNDED_KEYS = ('rsquare', 'rtriangle')          # 角を円弧で丸める波形
LINE_KEYS = ('square', 'trapezoid', 'rsquare', 'triangle', 'rtriangle', 'saw', 'rsaw')   # 直線でできた波形
PERIOD_KEYS = ['period', 'freq', 'cycles']
CUSTOM_KEYS = ['y', 'param', 'polar', 'param3']   # param3: 3D パラメトリック (z はスケッチの面から垂直)
CURVE_KEYS = ['spline', 'polyline']
AMP_KEYS = ['center', 'pp']
AXES_KEYS = ['model', 'sketch']
ANCHOR_KEYS = ['center', 'click', 'origin']
ROT_KEYS = ['0', '90', '180', '270']
ALIGN_KEYS = ['start', 'center']
PVMODE_KEYS = ['graphics', 'sketch']
PHASE_KEYS = ['deg', 'rad', 'frac']
CHOICES = {
    'preset': (PRESET_KEYS, 'p_'),
    'amp_mode': (AMP_KEYS, 'am_'),
    'axes': (AXES_KEYS, 'ax_'),
    'anchor': (ANCHOR_KEYS, 'an_'),
    'rot': (ROT_KEYS, 'rot_'),
    'align': (ALIGN_KEYS, 'al_'),
    'phase_unit': (PHASE_KEYS, 'pu_'),
    'period_mode': (PERIOD_KEYS, 'pm_'),
    'custom_mode': (CUSTOM_KEYS, 'cm_'),
    'curve_type': (CURVE_KEYS, 'ct_'),
    'cyc_type': (CYC_KEYS, 'cy_'),
    'cyc_size': (CYC_SIZE_KEYS, 'cs_'),
    'inv_mode': (INV_KEYS, 'im_'),
    'gear_dir': (GEAR_DIR_KEYS, 'gd_'),
    'chirp_mode': (CHIRP_KEYS, 'chm_'),
    'mod_type': (MOD_KEYS, 'mt_'),
    'combo_op': (COMBO_OPS, 'co_'),
    'ck_kind': (CLASSIC_KEYS, 'ck_'),
    'ik_kind': (INDUS_KEYS, 'ik_'),
    'ik_law': (CAM_LAWS, 'il_'),
    'ik_pat': (CAM_PATS, 'ip_'),
    'ik_thr': (THREAD_TYPES, 'it_'),
    'ik_side': (THREAD_SIDES, 'is_'),
    'combo_w1': (COMBO_WAVES, 'p_'),
    'combo_w2': (COMBO_WAVES, 'p_'),
    'combo_w3': (COMBO_WAVES, 'p_'),
    'spi_type': (SPIRAL_KEYS, 'sp_'),
    'clo_mode': (CLOTHOID_KEYS, 'cl_'),
    's3d_sample': (SAMPLE3D_KEYS, 's3_'),
}


def preset_name(key):
    return T('p_' + key)


DEFAULTS = {
    'preset': 'sine',
    'amp_mode': 'center',
    'A': '10 mm',
    'H': '20 mm',
    'period_mode': 'period',
    'period': '20 mm',
    'freq': '0.05',
    'cycles': '5',
    'phase_unit': 'deg',
    'phase': '0 deg',
    'phase_rad': '0 rad',
    'phase_frac': '0',
    'axes': 'model',
    'anchor': 'center',
    'rot': '0',
    'align': 'start',
    'flip': False,
    'offset': '0 mm',
    'duty': '50',
    'edge': '10',
    'radius': '2 mm',
    'decay': '50 mm',
    'x0': '0 mm',
    'length': '100 mm',
    'ppp': 24,
    'custom_mode': 'y',
    'expr_y': '10*sin(2*pi*x/50)',
    'x_start': '0',
    'x_end': '100',
    'expr_px': '20*cos(t)',
    'expr_py': '20*sin(t)',
    'expr_pz': '5*t/pi',
    'expr_r': '15*(1+cos(t))',
    't_start': '0',
    't_end': '2*pi',
    'count': 100,
    'curve_type': 'spline',
    'closed': False,
    'limit': '1000',
    'close_base': False,
    'base_y': '-20 mm',
    'cyc_type': 'cycloid',
    'cyc_size': 'radius',
    'cyc_r': '5 mm',
    'cyc_d': '3 mm',
    'cyc_R': '30 mm',
    'cyc_k': '0.6',
    'cyc_h': '10 mm',
    'cyc_lam': '30 mm',
    'cyc_n': 3,
    'inv_mode': 'curve',
    'inv_rb': '20 mm',
    'inv_rend': '30 mm',
    'inv_base': False,
    'inv_m': '2 mm',
    'inv_z': 20,
    'inv_alpha': '20 deg',
    'gear_pitch': True,
    'gear_circles': False,
    'gear_center': True,
    'gear_bore': '0 mm',
    'gear_thick': '0 mm',
    'gear_dir': 'one',
    'gear_flip': False,
    'chirp_p0': '20 mm',
    'chirp_p1': '4 mm',
    'chirp_mode': 'lin',
    'mod_type': 'am',
    'mod_period': '50 mm',
    'mod_depth': '50',
    'mod_index': '2',
    'spi_type': 'arch',
    'spi_r0': '2 mm',
    'spi_r1': '30 mm',
    'spi_turns': '5',
    'spi_height': '30 mm',
    'sweep_d': '0 mm',
    'clo_A': '30 mm',
    'clo_L': '60 mm',
    'clo_mode': 'one',
    'se_w': '40 mm',
    'se_h': '30 mm',
    'se_n': '4',
    's3d_sample': 'pick',
    'combo_op': 'sum',
    'ik_kind': 'cam', 'ik_law': 'cycloid', 'ik_pat': 'rdr', 'ik_h': '20 mm', 'ik_L': '100 mm', 'ik_rise': '40',
    'ik_dwell': '20', 'ik_count': '60', 'ik_m': '2 mm', 'ik_z': '5', 'ik_pa': '20 deg', 'ik_thr': 'metric',
    'ik_side': 'ext', 'ik_p': '1.5 mm', 'ik_n': '5', 'ik_t': '5 mm',
    'ck_kind': 'rose', 'ck_a': '20 mm', 'ck_b': '10 mm', 'ck_n': '5', 'ck_d': '1', 'ck_ph': '90 deg', 'ck_count': '360',
    'combo_w1': 'sine', 'combo_a1': '10 mm', 'combo_p1': '40 mm', 'combo_ph1': '0 deg',
    'combo_w2': 'sine', 'combo_a2': '4 mm', 'combo_p2': '10 mm', 'combo_ph2': '0 deg',
    'combo_use3': False,
    'combo_w3': 'sine', 'combo_a3': '2 mm', 'combo_p3': '5 mm', 'combo_ph3': '0 deg',
    'rot3_x': '0 deg',
    'rot3_y': '0 deg',
    'rot3_z': '0 deg',
}

# ================================================================ 数式評価 (カスタム式)

_NAMES = {}
for _n in ['sin', 'cos', 'tan', 'asin', 'acos', 'atan', 'atan2',
           'sinh', 'cosh', 'tanh', 'asinh', 'acosh', 'atanh',
           'sqrt', 'exp', 'log', 'log10', 'log2', 'floor', 'ceil',
           'fmod', 'hypot', 'degrees', 'radians']:
    _NAMES[_n] = getattr(math, _n)
_NAMES.update({
    'pi': math.pi, 'e': math.e, 'tau': TWO_PI,
    'abs': abs, 'min': min, 'max': max, 'pow': pow, 'round': round,
    'ln': math.log,
    'sign': lambda v: (v > 0) - (v < 0),
    'deg': math.radians,
})


def _frac(p):
    return p - math.floor(p)


def _sqr(p, d=0.5):
    return 1.0 if _frac(p) < d else -1.0


def _tri(p):
    q = _frac(p)
    return 4 * q if q < 0.25 else (2 - 4 * q if q < 0.75 else 4 * q - 4)


def _saw(p):
    q = _frac(p)
    return 2 * q if q < 0.5 else 2 * q - 2


def _trap(p, d=0.5, e=0.1):
    """台形波 (-1〜1)。d: 上側にいる割合 (高さの中央で測る)、e: 立ち上がり 1 回にかかる割合。"""
    q = _frac(p)
    if e <= 0:
        return _sqr(p, d)
    h = e / 2.0
    if q < h:
        return q / h
    if q < d - h:
        return 1.0
    if q < d + h:
        return 1.0 - (q - (d - h)) / h
    if q < 1 - h:
        return -1.0
    return -1.0 + (q - (1 - h)) / h


_NAMES.update({'frac': _frac, 'sqr': _sqr, 'tri': _tri, 'saw': _saw, 'trap': _trap})
_VARS = ('x', 't', 'theta', 'th')


def _compile(expr, allow_vars=True):
    s = (expr or '').strip().replace('^', '**')
    if not s:
        raise ValueError(T('err_empty'))
    try:
        code = compile(s, '<expr>', 'eval')
    except SyntaxError:
        raise ValueError(T('err_syntax', expr))
    for name in code.co_names:
        if name in _NAMES or (allow_vars and name in _VARS):
            continue
        raise ValueError(T('err_name', name))
    return code


def _eval(code, u=0.0):
    ns = dict(_NAMES)
    ns.update(x=u, t=u, theta=u, th=u)
    v = eval(code, {'__builtins__': {}}, ns)
    if isinstance(v, complex):
        raise ValueError('complex')
    return float(v)


def _number(expr, label):
    try:
        return _eval(_compile(expr, allow_vars=False))
    except ValueError as ex:
        raise ValueError('{}: {}'.format(label, ex))
    except Exception:
        raise ValueError(T('err_cannot', label, expr))


def compute_custom(p):
    """カスタム式の点列(mm)。定義されない点で分割したセグメントのリスト。"""
    mode = p['custom_mode']
    n = int(p['count'])
    if n < 2:
        raise ValueError(T('err_count'))

    if mode == 'y':
        a = _number(p['x_start'], T('x_start'))
        b = _number(p['x_end'], T('x_end'))
        fy = _compile(p['expr_y'])

        def point(u):
            return u, _eval(fy, u)
    else:
        a = _number(p['t_start'], T('t_start'))
        b = _number(p['t_end'], T('t_end'))
        if mode in ('param', 'param3'):
            fx = _compile(p['expr_px'])
            fy = _compile(p['expr_py'])
            if mode == 'param3':
                fz = _compile(p.get('expr_pz', '0'))

                def point(u):
                    return _eval(fx, u), _eval(fy, u), _eval(fz, u)
            else:
                def point(u):
                    return _eval(fx, u), _eval(fy, u)
        else:
            fr = _compile(p['expr_r'])

            def point(u):
                r = _eval(fr, u)
                return r * math.cos(u), r * math.sin(u)

    if a == b:
        raise ValueError(T('err_same'))
    lim = _number(p.get('limit', '1000'), T('limit'))
    if lim <= 0:
        raise ValueError(T('err_limit'))

    segments, cur = [], []
    for i in range(n):
        u = a + (b - a) * i / (n - 1)
        try:
            q = point(u)
            ok = all(math.isfinite(c) and abs(c) <= lim for c in q)
        except (ValueError, ZeroDivisionError, OverflowError, TypeError):
            ok = False
        if ok:
            if not cur or any(abs(a_ - b_) > 1e-7 for a_, b_ in zip(cur[-1], q)):
                cur.append(q)
        else:
            if len(cur) >= 2:
                segments.append(cur)
            cur = []
    if len(cur) >= 2:
        segments.append(cur)
    if not segments:
        raise ValueError(T('err_nopoints'))
    return segments


# ================================================================ 波形プリセット

def _sin(q):
    return math.sin(TWO_PI * q)


def wave_pieces(key, duty=0.5, edge=0.1):
    """1 周期 (位相 q: 0〜1) を区間に分けた定義。
    戻り値: (区間リスト, 周期の境目でなめらかにつながるか)
    区間: (q0, q1, 'curve' or 'line', 関数 q -> 正規化した値 -1〜1)"""
    if key in ('sine', 'damped'):
        # 半周期ごとの短いスプラインに分ける (変曲点で区切るので継ぎ目はなめらか。
        # 長い 1 本のスプラインは Fusion の計算が非常に重くなる)
        return [(0.0, 0.5, 'curve', _sin), (0.5, 1.0, 'curve', _sin)], False
    if key in ('square', 'rsquare'):
        d = duty
        return [(0.0, d, 'line', lambda q: 1.0), (d, 1.0, 'line', lambda q: -1.0)], False
    if key == 'trapezoid':
        return [(0.0, 1.0, 'line', lambda q: _trap(q, duty, edge))], False
    if key in ('triangle', 'rtriangle'):
        return [(0.0, 0.25, 'line', lambda q: 4 * q),
                (0.25, 0.75, 'line', lambda q: 2 - 4 * q),
                (0.75, 1.0, 'line', lambda q: 4 * q - 4)], False
    if key == 'saw':
        return [(0.0, 0.5, 'line', lambda q: 2 * q),
                (0.5, 1.0, 'line', lambda q: 2 * q - 2)], False
    if key == 'rsaw':
        return [(0.0, 0.5, 'line', lambda q: -2 * q),
                (0.5, 1.0, 'line', lambda q: 2 - 2 * q)], False
    if key == 'fullrect':
        return [(0.0, 0.5, 'curve', _sin),
                (0.5, 1.0, 'curve', lambda q: -_sin(q))], False
    if key == 'halfrect':
        return [(0.0, 0.5, 'curve', _sin),
                (0.5, 1.0, 'line', lambda q: 0.0)], False
    raise ValueError(T('err_unknown', key))


def resolve_period(v):
    """周期の指定方法から λ (mm) を求める。"""
    m = v['period_mode']
    if m == 'period':
        lam = v['period']
    elif m == 'freq':
        if v['freq'] <= 0:
            raise ValueError(T('err_freq'))
        lam = 1.0 / v['freq']
    else:
        if v['cycles'] <= 0:
            raise ValueError(T('err_cycles'))
        lam = v['length'] / v['cycles']
    if lam <= 0:
        raise ValueError(T('err_period'))
    return lam


SPLINE_CHUNK = 40   # 1 本のスプラインの点の数の上限 (多いと Fusion の計算が急に重くなる)


def chunk_points(pts, n=SPLINE_CHUNK):
    """長い点列を、端の点を共有する短い点列に分ける。"""
    if len(pts) <= n:
        return [pts]
    k = int(math.ceil((len(pts) - 1) / float(n - 1)))
    step = (len(pts) - 1) / float(k)
    out, start = [], 0
    for i in range(1, k + 1):
        end = int(round(i * step))
        out.append(pts[start:end + 1])
        start = end
    return out


def estimate_cost(runs, closed_seg=None):
    """作成するスケッチの曲線の本数と点の数の目安。"""
    if closed_seg is not None:
        return len(chunk_points(closed_seg)), len(closed_seg)
    ents = pts = 0
    for kind, p in runs:
        pts += len(p)
        ents += 1 if kind in ('curve', 'curve3', 'arc', 'circle', 'ccircle', 'point') else max(1, len(p) - 1)
    return ents, pts


HEAVY_ENTITIES = 400
HEAVY_POINTS = 4000
HEAVY_POINTS_3D = 2000   # 3D の曲線は点の割に遅い (実機、つる巻き線: 1313 点で 26 秒、2298 点で 71 秒、3283 点で 139 秒)
SLOW_ENTITIES = 60     # スケッチでのプレビューに時間がかかる目安 (これを超えたら線で表示する)
SLOW_POINTS = 1500
SLOW_CLOSED_POINTS = 150   # 閉じた式の曲線は 1 本の閉じたスプラインになり、点が多いとスケッチでのプレビューが遅い


def needs_heavy_confirm(runs, ents, pts):
    """作成の前に、時間がかかることを確認するか。"""
    limit = HEAVY_POINTS_3D if any(kind == 'curve3' for kind, _ in runs) else HEAVY_POINTS
    return ents > HEAVY_ENTITIES or pts > limit


def _simplify_line(pts):
    """折れ線の一直線上にある中間点を除く。"""
    out = []
    for p in pts:
        if out and abs(out[-1][0] - p[0]) < 1e-9 and abs(out[-1][1] - p[1]) < 1e-9:
            continue
        if len(out) >= 2:
            (ax, ay), (bx, by) = out[-2], out[-1]
            cross = (bx - ax) * (p[1] - ay) - (by - ay) * (p[0] - ax)
            dot = (bx - ax) * (p[0] - bx) + (by - ay) * (p[1] - by)
            if abs(cross) < 1e-9 and dot > 0:
                out[-1] = p
                continue
        out.append(p)
    return out


def wave_span(v, lam):
    """振幅 1 のときの波形の全体の幅 (山〜谷)。"""
    key = v['preset']
    if key in ('fullrect', 'halfrect'):
        return 1.0
    if key == 'mod' and v.get('mod_type', 'am') == 'am':
        # 振幅変調: 描く範囲での実際のふれ幅を細かく調べる
        L, n = v['length'], 4000
        vals = [sweep_value(v, lam, x) for x in (L * i / n for i in range(n + 1))]
        return max(vals) - min(vals)
    if key != 'damped':
        return 2.0
    # 減衰サイン波: 描く範囲での実際のふれ幅を細かく調べる
    L, ph, tau = v['length'], v['phase'] / TWO_PI, v['decay']
    n = 4000
    vals = [math.exp(-x / tau) * math.sin(TWO_PI * (x / lam + ph))
            for x in (L * i / n for i in range(n + 1))]
    return max(vals) - min(vals)


def effective_amp(v, lam):
    """(振幅 A, 全体の幅 H) を返す。"""
    span = wave_span(v, lam)
    if v.get('amp_mode', 'center') == 'pp':
        H = v['H']
        if H <= 0:
            raise ValueError(T('err_height'))
        if span <= 1e-12:
            raise ValueError(T('err_height'))
        return H / span, H
    return v['A'], abs(v['A']) * span


def sweep_phase(v, lam, x):
    """チャープ・周波数変調の位相 (周期の数, 0 から数える)。x は描き始めからの距離 (mm)。"""
    key = v['preset']
    if key == 'chirp':
        f0, f1, L = 1.0 / v['chirp_p0'], 1.0 / v['chirp_p1'], v['length']
        if v.get('chirp_mode', 'lin') == 'exp' and abs(f1 / f0 - 1.0) > 1e-9:
            k = math.log(f1 / f0)
            return f0 * L / k * (math.exp(k * x / L) - 1.0)
        return f0 * x + (f1 - f0) * x * x / (2.0 * L)
    if v.get('mod_type', 'am') == 'fm':
        return x / lam + v['mod_index'] / TWO_PI * math.sin(TWO_PI * x / v['mod_period'])
    return x / lam


def sweep_value(v, lam, x):
    """振幅 1 のときの y (x は描き始めからの距離)。振幅変調は山の高さが最大 1 になるように割る。"""
    y = math.sin(TWO_PI * (sweep_phase(v, lam, x) + v['phase'] / TWO_PI))
    if v['preset'] == 'mod' and v.get('mod_type', 'am') == 'am':
        m = v['mod_depth']
        y *= (1.0 + m * math.sin(TWO_PI * x / v['mod_period'])) / (1.0 + m)
    return y


def check_sweep(v):
    key = v['preset']
    if key == 'chirp':
        if v['chirp_p0'] <= 0 or v['chirp_p1'] <= 0:
            raise ValueError(T('err_chirp'))
    else:
        if v['mod_period'] <= 0:
            raise ValueError(T('err_mod_period'))
        if v.get('mod_type', 'am') == 'am' and not (0 <= v['mod_depth'] <= 1):
            raise ValueError(T('err_mod_depth'))
        if v.get('mod_type', 'am') == 'fm' and v['mod_index'] < 0:
            raise ValueError(T('err_mod_index'))


def compute_sweep(v, lam, A):
    """チャープ・変調波。半周期ごと (0 を横切るところ) で短いスプラインに分ける。"""
    L, x0, c, ppp = v['length'], v['x0'], v['offset'], int(v['ppp'])
    ph = v['phase'] / TWO_PI
    # 細かく調べて、位相の進みが最も速いところでも 1 周期に ppp 点になる刻みにする
    n0 = 2000
    ph_s = [sweep_phase(v, lam, L * i / n0) for i in range(n0 + 1)]
    fmax = max(abs(ph_s[i + 1] - ph_s[i]) for i in range(n0)) * n0 / L
    total = sum(abs(ph_s[i + 1] - ph_s[i]) for i in range(n0))
    if total * ppp > MAX_POINTS:
        raise ValueError(T('err_too_many', round(total, 1)))
    n = max(16, int(math.ceil(L * fmax * ppp)))
    half = lambda x: math.floor(2.0 * (sweep_phase(v, lam, x) + ph))
    runs, cur = [], []
    prev_x, prev_h = 0.0, half(0.0)
    cur.append((x0, c + A * sweep_value(v, lam, 0.0)))
    for i in range(1, n + 1):
        x = L * i / n
        h = half(x)
        if h != prev_h:
            # 0 を横切る点を二分法で求め、そこで区切る
            a, b = prev_x, x
            for _ in range(40):
                mid = (a + b) / 2.0
                if half(mid) == prev_h:
                    a = mid
                else:
                    b = mid
            xc = (a + b) / 2.0
            cur.append((x0 + xc, c + A * sweep_value(v, lam, xc)))
            if len(cur) >= 3:
                runs.append(('curve', cur))
            elif len(cur) == 2:
                runs.append(('line', cur))
            cur = [cur[-1]]
            prev_h = h
        if x - (cur[-1][0] - x0) > 1e-9:
            cur.append((x0 + x, c + A * sweep_value(v, lam, x)))
        prev_x = x
    if len(cur) >= 3:
        runs.append(('curve', cur))
    elif len(cur) == 2:
        runs.append(('line', cur))
    out = []
    for k, pts in runs:
        if k == 'curve':
            out.extend(('curve', q) for q in chunk_points(pts))
        else:
            out.append((k, pts))
    return out


# ---------------------------------------------------------------- 合成波

# 成分の波形の、1 周期の中の折れ目 (位相 0〜1) と、そこで値が飛ぶか
_COMBO_BREAKS = {'sine': ((), False), 'square': ((0.0, 0.5), True),
                 'triangle': ((0.25, 0.75), False), 'saw': ((0.5,), True)}


_COMBO_DEF = ((10.0, 40.0), (4.0, 10.0), (2.0, 5.0))   # 欄がないときの (振幅, 周期) mm


def combo_parts(v):
    """使う成分の並び [(波形, 振幅 A, 周期 λ, 位相 (周期単位)), ...]。"""
    out = []
    for j in range(1, COMBO_N + 1):
        if j == 3 and not v.get('combo_use3'):
            continue
        w = v.get('combo_w%d' % j, 'sine')
        dA, dP = _COMBO_DEF[j - 1]
        lam = v.get('combo_p%d' % j, dP)
        if lam <= 0:
            raise ValueError(T('err_combo_period', j))
        out.append((w, v.get('combo_a%d' % j, dA), lam, v.get('combo_ph%d' % j, 0.0) / TWO_PI))
    return out


def _combo_shape(w, p):
    """成分の形 (-1〜1)。p は周期単位の位相。"""
    q = p - math.floor(p)
    for q0, q1, _kind, fn in wave_pieces(w)[0]:
        if q0 - 1e-12 <= q < q1:
            return fn(q)
    return wave_pieces(w)[0][-1][3](q)


def combo_value(v, parts, x, side=0):
    """x (描き始めからの距離) での y (中心の高さを除く)。side: 値が飛ぶ点で左 (-1) / 右 (+1) の値を取る。"""
    x = x + side * 1e-9
    vals = [(A, _combo_shape(w, x / lam + ph)) for w, A, lam, ph in parts]
    if v.get('combo_op', 'sum') == 'prod':
        y = vals[0][0]
        for _A, f in vals:
            y *= f
        return y
    return sum(A * f for A, f in vals)


def compute_combo(v):
    """合成波。成分の折れ目・飛びで区切り、区間ごとにスプライン (直線だけなら折れ線) にする。"""
    L, x0, c, ppp = v['length'], v['x0'], v['offset'], int(v['ppp'])
    if L <= 0:
        raise ValueError(T('err_length'))
    if ppp < 4:
        raise ValueError(T('err_ppp'))
    parts = combo_parts(v)
    lam_min = min(lam for _w, _A, lam, _ph in parts)
    if L / lam_min * ppp > MAX_POINTS:
        raise ValueError(T('err_too_many', round(L / lam_min, 1)))
    prod = v.get('combo_op', 'sum') == 'prod'
    linear = not prod and all(w != 'sine' for w, _A, _lam, _ph in parts)
    # 区切りの点 (描き始めからの距離)
    cuts, jumps = {0.0, L}, set()
    for w, _A, lam, ph in parts:
        qs, jump = _COMBO_BREAKS[w]
        if not qs:
            continue
        k0, k1 = int(math.floor(-ph)) - 1, int(math.ceil(L / lam - ph)) + 1
        for k in range(k0, k1 + 1):
            for q in qs:
                x = (k + q - ph) * lam
                if 1e-9 < x < L - 1e-9:
                    x = round(x, 9)
                    cuts.add(x)
                    if jump:
                        jumps.add(x)
    cuts = sorted(cuts)
    merged = [cuts[0]]
    for x in cuts[1:]:
        if x - merged[-1] > 1e-7:
            merged.append(x)
    cuts = merged
    P = lambda x, side: (x0 + x, c + combo_value(v, parts, x, side))
    runs, poly = [], []

    def flush_poly():
        if len(poly) >= 2:
            runs.append(('line', list(poly)))
        del poly[:]

    for i in range(len(cuts) - 1):
        a, b = cuts[i], cuts[i + 1]
        pa, pb = P(a, +1 if i > 0 else 0), P(b, -1 if i + 1 < len(cuts) - 1 else 0)
        if i > 0 and abs(pa[1] - P(a, -1)[1]) > 1e-7:     # 値が飛ぶ: 縦の線
            if linear:
                poly.append(pa)
            else:
                runs.append(('line', [P(a, -1), pa]))
        if linear:
            if not poly:
                poly.append(pa)
            poly.append(pb)
            continue
        n = max(2, int(math.ceil((b - a) / lam_min * ppp)))
        pts = [pa] + [P(a + (b - a) * k / n, 0) for k in range(1, n)] + [pb]
        runs.extend(('curve', q) for q in chunk_points(pts))
    flush_poly()
    return runs


def combo_to_formula(v):
    """合成波と同じ形になるカスタム式。"""
    parts = combo_parts(v)
    x0, L, c = v['x0'], v['length'], v['offset']
    G = _g
    xs = '(x-{})'.format(G(x0)) if x0 > 0 else ('(x+{})'.format(G(-x0)) if x0 < 0 else 'x')
    terms = []
    for w, A, lam, ph in parts:
        p = '{}/{}'.format(xs, G(lam))
        p = '({}{}{})'.format(p, '+' if ph > 0 else '-', G(abs(ph))) if ph else '(' + p + ')'
        f = {'sine': 'sin(2*pi*{})', 'square': 'sqr({}, 0.5)', 'triangle': 'tri({})', 'saw': 'saw({})'}[w].format(p)
        terms.append((A, f))
    if v.get('combo_op', 'sum') == 'prod':
        body = '{}*{}'.format(G(terms[0][0]), '*'.join(f for _A, f in terms))
    else:
        body = ' + '.join('{}*{}'.format(G(A), f) for A, f in terms).replace('+ -', '- ')
    if c:
        body = '{} + {}'.format(G(c), body)
    lam_min = min(lam for _w, _A, lam, _ph in parts)
    count = max(2, min(5000, int(math.ceil(L / lam_min * max(int(v['ppp']), 40))) + 1))
    return {
        'preset': 'custom', 'custom_mode': 'y', 'expr_y': body,
        'x_start': G(x0), 'x_end': G(x0 + L), 'count': count, 'curve_type': 'spline',
        'limit': G(max(1000.0, abs(x0) + L + abs(c) + sum(abs(A) for A, _f in terms) * 2)),
    }


def combo_summary(v, runs):
    parts = combo_parts(v)
    g = lambda x: '{:g}'.format(round(x, 4))
    op = v.get('combo_op', 'sum')
    desc = (' × ' if op == 'prod' else ' + ').join(
        '{}({}, λ={})'.format(T('p_' + w), g(A), g(lam)) for w, A, lam, _ph in parts)
    ys = [y for _k, pts in runs for _x, y in pts]
    H = (max(ys) - min(ys)) if ys else 0.0
    f = T('sum_combo', T('co_' + op), desc)
    return f, T('sum_combo_h', g(H), g(min(lam for _w, _A, lam, _ph in parts)))


def compute_preset(v):
    """プリセット波形の作図データ。
    v: 数値の辞書 (mm / rad / 0〜1)
    戻り値: [(kind, [(x, y), ...]), ...]  kind は 'curve' か 'line'。全体で一続き。"""
    key = v['preset']
    L, x0, c = v['length'], v['x0'], v['offset']
    if L <= 0:
        raise ValueError(T('err_length'))
    if key == 'combo':
        return compute_combo(v)
    if key == 'chirp':
        check_sweep(v)
        lam = v['chirp_p0']                # 共通の「周期」は使わない
    else:
        lam = resolve_period(v)
    if key in SWEEP_KEYS:
        if key == 'mod':
            check_sweep(v)
        if int(v['ppp']) < 4:
            raise ValueError(T('err_ppp'))
        return compute_sweep(v, lam, effective_amp(v, lam)[0])
    duty = v['duty']
    if key in ('square', 'trapezoid', 'rsquare') and not (0 < duty < 1):
        raise ValueError(T('err_duty'))
    edge = v.get('edge', 0.1)
    if key == 'trapezoid' and not (0 < edge <= min(duty, 1 - duty) + 1e-12):
        raise ValueError(T('err_edge', _g(min(duty, 1 - duty) * 100)))
    if key in ROUNDED_KEYS and v.get('radius', 0) < 0:
        raise ValueError(T('err_radius'))
    if key == 'damped' and v['decay'] <= 0:
        raise ValueError(T('err_decay'))
    ppp = int(v['ppp'])
    if ppp < 4:
        raise ValueError(T('err_ppp'))
    if L / lam * ppp > MAX_POINTS:
        raise ValueError(T('err_too_many', round(L / lam, 1)))
    A = effective_amp(v, lam)[0]

    pieces, smooth = wave_pieces(key, duty, edge)
    ph = v['phase'] / TWO_PI
    p_start, p_end = ph, ph + L / lam

    def pt(p, fn, k):
        x = x0 + (p - ph) * lam
        y = fn(p - k)
        if key == 'damped':
            y *= math.exp(-(x - x0) / v['decay'])
        return (x, c + A * y)

    runs = []
    for k in range(int(math.floor(p_start)), int(math.floor(p_end)) + 1):
        for q0, q1, kind, fn in pieces:
            pa, pb = max(k + q0, p_start), min(k + q1, p_end)
            if pb - pa <= 1e-12:
                continue
            if kind == 'line' and key == 'trapezoid':
                # 台形の角 (区間の中の折れ目) も点にする
                h = edge / 2.0
                qs = [pa] + [k + q for q in (h, duty - h, duty + h, 1 - h) if pa < k + q < pb] + [pb]
                pts = [pt(q, fn, k) for q in qs]
            elif kind == 'line':
                pts = [pt(pa, fn, k), pt(pb, fn, k)]
            else:
                n = max(2, int(math.ceil((pb - pa) * ppp)))
                pts = [pt(pa + (pb - pa) * i / n, fn, k) for i in range(n + 1)]
            if runs and runs[-1][0] == kind and (kind == 'line' or smooth):
                last = runs[-1][1]
                if abs(last[-1][0] - pts[0][0]) < 1e-9 and abs(last[-1][1] - pts[0][1]) < 1e-9:
                    pts = pts[1:]
                last.extend(pts)
            else:
                runs.append((kind, pts))
    runs = [(k, _simplify_line(p) if k == 'line' else p) for k, p in runs]
    if key in ROUNDED_KEYS:
        r = v.get('radius', 0.0)
        pts = []
        for _, p in runs:
            pts.extend(p if not pts else p[1:])
        runs, v['r_eff'] = fillet_polyline(pts, r)
    return runs


def fillet_polyline(pts, r):
    """折れ線の角 (端を除く) を半径 r の円弧で丸める。
    戻り値: (runs, 実際に使えた最小の半径)。円弧は ('arc', [始点, 弧の途中の点, 終点])。
    角をはさむ辺が短いときは、辺の半分までに収まるよう半径を小さくする。"""
    if r <= 0 or len(pts) < 3:
        return [('line', pts)], 0.0 if r <= 0 else r
    runs, cur, r_min = [], [pts[0]], r
    for i in range(1, len(pts) - 1):
        (ax, ay), (bx, by), (cx, cy) = pts[i - 1], pts[i], pts[i + 1]
        l1, l2 = math.hypot(bx - ax, by - ay), math.hypot(cx - bx, cy - by)
        if l1 < 1e-9 or l2 < 1e-9:
            continue
        u1 = ((bx - ax) / l1, (by - ay) / l1)
        u2 = ((cx - bx) / l2, (cy - by) / l2)
        cosv = max(-1.0, min(1.0, u1[0] * u2[0] + u1[1] * u2[1]))
        turn = math.acos(cosv)                   # 曲がる角度
        if turn < 1e-6 or turn > math.pi - 1e-6:
            cur.append((bx, by))
            continue
        tn = math.tan(turn / 2.0)
        t = min(r * tn, l1 / 2.0, l2 / 2.0)      # 角から円弧の端までの長さ
        rr = t / tn
        r_min = min(r_min, rr)
        t1 = (bx - u1[0] * t, by - u1[1] * t)
        t2 = (bx + u2[0] * t, by + u2[1] * t)
        # 円の中心は、角の内側 (曲がる側) に rr
        side = 1.0 if (u1[0] * u2[1] - u1[1] * u2[0]) > 0 else -1.0
        n1 = (-u1[1] * side, u1[0] * side)
        ccx, ccy = t1[0] + n1[0] * rr, t1[1] + n1[1] * rr
        dx, dy = bx - ccx, by - ccy
        dl = math.hypot(dx, dy)
        mid = (ccx + dx / dl * rr, ccy + dy / dl * rr)
        cur.append(t1)
        if len(cur) >= 2:
            runs.append(('line', cur))
        runs.append(('arc', [t1, mid, t2]))
        cur = [t2]
    cur.append(pts[-1])
    if len(cur) >= 2 and math.hypot(cur[-1][0] - cur[0][0], cur[-1][1] - cur[0][1]) > 1e-9:
        runs.append(('line', cur))
    return runs, r_min


def arc_points(p0, pm, p1, n=16):
    """3 点を通る円弧を n 区間の折れ線にする (プレビュー用)。"""
    (x1, y1), (x2, y2), (x3, y3) = p0, pm, p1
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return [p0, p1]
    ux = ((x1 * x1 + y1 * y1) * (y2 - y3) + (x2 * x2 + y2 * y2) * (y3 - y1) + (x3 * x3 + y3 * y3) * (y1 - y2)) / d
    uy = ((x1 * x1 + y1 * y1) * (x3 - x2) + (x2 * x2 + y2 * y2) * (x1 - x3) + (x3 * x3 + y3 * y3) * (x2 - x1)) / d
    r = math.hypot(x1 - ux, y1 - uy)
    a0 = math.atan2(y1 - uy, x1 - ux)
    am = math.atan2(y2 - uy, x2 - ux)
    a1 = math.atan2(y3 - uy, x3 - ux)

    def ccw(a, b):
        return (b - a) % TWO_PI
    sweep = ccw(a0, a1)
    if ccw(a0, am) > sweep:                     # 途中の点を通る向きは時計回り
        sweep = sweep - TWO_PI
    return [(ux + r * math.cos(a0 + sweep * i / n), uy + r * math.sin(a0 + sweep * i / n)) for i in range(n + 1)]


def run_points(kind, p):
    """runs の 1 つを、表示用の折れ線の点にする。円は ('circle', [中心, 円周上の 1 点])。"""
    if kind == 'arc':
        return arc_points(*p)
    if kind == 'point':
        return []
    if kind in ('circle', 'ccircle'):
        (cx, cy), (px, py) = p
        r = math.hypot(px - cx, py - cy)
        return [(cx + r * math.cos(TWO_PI * i / 64.0), cy + r * math.sin(TWO_PI * i / 64.0)) for i in range(65)]
    return p


def _g(v):
    return '{:.10g}'.format(v)


def preset_to_formula(v):
    """プリセットと同じ形になるカスタム式 (y = f(x)) の設定を返す。"""
    key = v['preset']
    if key == 'combo':
        return combo_to_formula(v)
    if key in SWEEP_KEYS:
        return sweep_to_formula(v)
    lam = resolve_period(v)
    A = effective_amp(v, lam)[0]
    x0, L, c = v['x0'], v['length'], v['offset']
    ph = v['phase'] / TWO_PI
    xs = '(x-{})'.format(_g(x0)) if x0 > 0 else ('(x+{})'.format(_g(-x0)) if x0 < 0 else 'x')
    p = '{}/{}'.format(xs, _g(lam))
    if ph:
        p = '({}{}{})'.format(p, '+' if ph > 0 else '-', _g(abs(ph)))
    else:
        p = '(' + p + ')'
    if key in ROUNDED_KEYS:
        raise ValueError(T('err_no_formula'))
    s2 = 'sin(2*pi*{})'.format(p)
    a = _g(A)
    body = {
        'sine': '{}*{}'.format(a, s2),
        'square': '{}*sqr({}, {})'.format(a, p, _g(v['duty'])),
        'trapezoid': '{}*trap({}, {}, {})'.format(a, p, _g(v['duty']), _g(v.get('edge', 0.1))),
        'triangle': '{}*tri({})'.format(a, p),
        'saw': '{}*saw({})'.format(a, p),
        'rsaw': '-{}*saw({})'.format(a, p),
        'fullrect': '{}*abs({})'.format(a, s2),
        'halfrect': '{}*max(0, {})'.format(a, s2),
        'damped': '{}*exp(-{}/{})*{}'.format(a, xs, _g(v['decay']), s2),
    }[key]
    if c:
        body = '{} - {}'.format(_g(c), body[1:]) if body.startswith('-') else '{} + {}'.format(_g(c), body)
    cyc = L / lam
    smooth = key in ('sine', 'damped')
    per_cycle = int(v['ppp']) if smooth else 200
    count = max(2, min(5000, int(math.ceil(cyc * per_cycle)) + 1))
    return {
        'preset': 'custom', 'custom_mode': 'y', 'expr_y': body,
        'x_start': _g(x0), 'x_end': _g(x0 + L), 'count': count,
        'curve_type': 'spline' if smooth else 'polyline',
        'limit': _g(max(1000.0, abs(x0) + L + abs(c) + abs(A) * 2)),
    }


def sweep_to_formula(v):
    """チャープ・変調波と同じ形になるカスタム式。"""
    key = v['preset']
    check_sweep(v)
    lam = v['chirp_p0'] if key == 'chirp' else resolve_period(v)
    A = effective_amp(v, lam)[0]
    x0, L, c = v['x0'], v['length'], v['offset']
    ph = v['phase'] / TWO_PI
    G = _g
    xs = '(x-{})'.format(G(x0)) if x0 > 0 else ('(x+{})'.format(G(-x0)) if x0 < 0 else 'x')
    if key == 'chirp':
        f0, f1 = 1.0 / v['chirp_p0'], 1.0 / v['chirp_p1']
        if v.get('chirp_mode', 'lin') == 'exp' and abs(f1 / f0 - 1.0) > 1e-9:
            k = math.log(f1 / f0)
            phase = '{}*(exp({}*{})-1)'.format(G(f0 * L / k), G(k / L), xs)
        else:
            phase = '({}*{}+{}*{}**2)'.format(G(f0), xs, G((f1 - f0) / (2.0 * L)), xs)
    elif v.get('mod_type', 'am') == 'fm':
        phase = '({}/{}+{}*sin(2*pi*{}/{}))'.format(xs, G(lam), G(v['mod_index'] / TWO_PI), xs, G(v['mod_period']))
    else:
        phase = '({}/{})'.format(xs, G(lam))
    if ph:
        phase = '({}{}{})'.format(phase, '+' if ph > 0 else '-', G(abs(ph)))
    body = '{}*sin(2*pi*{})'.format(G(A), phase)
    if key == 'mod' and v.get('mod_type', 'am') == 'am':
        m = v['mod_depth']
        body = '{}*(1+{}*sin(2*pi*{}/{}))*sin(2*pi*{})'.format(G(A / (1.0 + m)), G(m), xs, G(v['mod_period']), phase)
    if c:
        body = '{} + {}'.format(G(c), body)
    n0 = 400
    total = sum(abs(sweep_phase(v, lam, L * (i + 1) / n0) - sweep_phase(v, lam, L * i / n0)) for i in range(n0))
    count = max(2, min(5000, int(math.ceil(total * int(v['ppp']))) + 1))
    return {
        'preset': 'custom', 'custom_mode': 'y', 'expr_y': body,
        'x_start': G(x0), 'x_end': G(x0 + L), 'count': count, 'curve_type': 'spline',
        'limit': G(max(1000.0, abs(x0) + L + abs(c) + abs(A) * 2)),
    }


# ---------------------------------------------------------------- 式 → プリセット (逆変換)

_NUM = r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?'
_UN = r'(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?'
_XS = r'(?:x|\(x[-+]' + _UN + r'\))'
_P = r'\((?P<xs>' + _XS + r')/(?P<lam>' + _UN + r')(?P<ph>[-+]' + _UN + r')?\)'
_S2 = r'sin\(2\*pi\*' + _P + r'\)'
_BODY = [
    ('sine', r'sin\(2\*pi\*' + _P + r'\)'),
    ('square', r'sqr\(' + _P + r',(?P<d>' + _UN + r')\)'),
    ('trapezoid', r'trap\(' + _P + r',(?P<d>' + _UN + r'),(?P<e>' + _UN + r')\)'),
    ('triangle', r'tri\(' + _P + r'\)'),
    ('saw', r'saw\(' + _P + r'\)'),
    ('fullrect', r'abs\(' + _S2 + r'\)'),
    ('halfrect', r'max\(0,' + _S2 + r'\)'),
    ('damped', r'exp\(-(?P<xe>' + _XS + r')/(?P<tau>' + _UN + r')\)\*' + _S2),
]


def _xs_shift(xs):
    """'x' -> 0, '(x-3)' -> 3, '(x+2)' -> -2"""
    if xs == 'x':
        return 0.0
    return -float(xs[2:-1])


def _parse_body(b):
    """'-10*saw((x/20))' のような本体を解析。(key, A, xs0, lam, ph, extra) or None"""
    import re
    sign = 1.0
    if b.startswith('-'):
        sign, b = -1.0, b[1:]
    elif b.startswith('+'):
        b = b[1:]
    m = re.match(r'^(' + _UN + r')\*(.*)$', b)
    A = 1.0
    if m:
        A, b = float(m.group(1)), m.group(2)
    for key, pat in _BODY:
        m = re.match('^' + pat + '$', b)
        if not m:
            continue
        gd = m.groupdict()
        A *= sign
        if key == 'saw' and A < 0:
            key, A = 'rsaw', -A
        extra = {}
        if key in ('square', 'trapezoid'):
            extra['duty'] = float(gd['d'])
        if key == 'trapezoid':
            extra['edge'] = float(gd['e'])
        if key == 'damped':
            extra['tau'] = float(gd['tau'])
            extra['xe'] = _xs_shift(gd['xe'])
        return key, A, _xs_shift(gd['xs']), float(gd['lam']), float(gd['ph'] or 0), extra
    return None


def parse_formula(expr):
    """カスタム式 (y = f(x)) がプリセット波形の形なら、その内容を返す。"""
    import re
    e = (expr or '').replace(' ', '').replace('^', '**')
    if not e:
        return None
    cands = [(0.0, e)]
    m = re.match(r'^(' + _NUM + r')([-+])(.+)$', e)          # c + 本体
    if m:
        cands.append((float(m.group(1)), ('-' if m.group(2) == '-' else '') + m.group(3)))
    m = re.match(r'^(.+?)([-+])(' + _UN + r')$', e)           # 本体 + c
    if m:
        cands.append(((-1 if m.group(2) == '-' else 1) * float(m.group(3)), m.group(1)))
    for c, body in cands:
        r = _parse_body(body)
        if r:
            key, A, xs0, lam, ph, extra = r
            if lam <= 0:
                return None
            return dict(key=key, A=A, xs0=xs0, lam=lam, ph=ph, c=c, **extra)
    return None


def formula_to_state(st):
    """カスタム式の設定 st を、プリセットの寸法 (式の文字列) に変換。読めなければ None。"""
    if st.get('custom_mode') != 'y':
        return None
    p = parse_formula(st.get('expr_y'))
    if not p:
        return None
    try:
        xa = _number(st['x_start'], 'x')
        xb = _number(st['x_end'], 'x')
    except ValueError:
        return None
    if xb <= xa:
        return None
    L, lam, key = xb - xa, p['lam'], p['key']
    # 描き始め (x_start) での位相に直す
    cyc = (xa - p['xs0']) / lam + p['ph']
    deg = (cyc - math.floor(cyc)) * 360.0
    if deg > 180:
        deg -= 360
    A = p['A']
    if key == 'damped':
        A *= math.exp(-(xa - p['xe']) / p['tau'])
    upd = {
        'preset': key,
        'A': '{} mm'.format(_g(A)),
        'period': '{} mm'.format(_g(lam)),
        'freq': _g(1.0 / lam),
        'cycles': _g(L / lam),
        'phase': '{} deg'.format(_g(round(deg, 9))),
        'phase_rad': '{} rad'.format(_g(round(math.radians(deg), 12))),
        'phase_frac': _g(round(deg / 360.0, 12)),
        'offset': '{} mm'.format(_g(p['c'])),
        'x0': '{} mm'.format(_g(xa)),
        'length': '{} mm'.format(_g(L)),
    }
    if key in ('square', 'trapezoid'):
        upd['duty'] = _g(p['duty'] * 100)
    if key == 'trapezoid':
        upd['edge'] = _g(p['edge'] * 100)
    if key == 'damped':
        upd['decay'] = '{} mm'.format(_g(p['tau']))
    v = {'preset': key, 'length': L, 'phase': math.radians(deg),
         'decay': p.get('tau', 1.0)}
    upd['H'] = '{} mm'.format(_g(abs(A) * wave_span(v, lam)))
    return upd


def preset_summary(v):
    """ダイアログに出す式と周期の説明。"""
    key = v['preset']
    if key in SWEEP_KEYS:
        return sweep_summary(v)
    lam = resolve_period(v)
    A, H = effective_amp(v, lam)
    c, x0 = v['offset'], v['x0']
    deg = math.degrees(v['phase'])
    arg = '2π(x−{:g})/{:g}'.format(round(x0, 4), round(lam, 4)) if x0 else '2πx/{:g}'.format(round(lam, 4))
    if deg:
        arg += ' {} {:g}°'.format('+' if deg > 0 else '−', abs(round(deg, 3)))
    tail = ' {} {:g}'.format('+' if c >= 0 else '−', abs(round(c, 4))) if c else ''
    a = '{:g}'.format(round(A, 4))
    if key == 'sine':
        f = 'y = {}·sin({}){}'.format(a, arg, tail)
    elif key == 'damped':
        ex = '(x−{:g})'.format(round(x0, 4)) if x0 else 'x'
        f = 'y = {}·e<sup>−{}/{:g}</sup>·sin({}){}'.format(a, ex, round(v['decay'], 4), arg, tail)
    elif key == 'fullrect':
        f = 'y = {}·|sin({})|{}'.format(a, arg, tail)
    elif key == 'halfrect':
        f = 'y = {}·max(0, sin({})){}'.format(a, arg, tail)
    elif key == 'square':
        f = T('sum_square', preset_name(key), a, '{:g}'.format(round(v['duty'] * 100, 2)))
    elif key == 'trapezoid':
        f = T('sum_trap', preset_name(key), a, '{:g}'.format(round(v['duty'] * 100, 2)),
              '{:g}'.format(round(v.get('edge', 0.1) * 100, 2)))
    elif key in ROUNDED_KEYS:
        r = v.get('radius', 0.0)
        f = T('sum_round', preset_name(key), a, '{:g}'.format(round(r, 4)))
        if key == 'rsquare':
            f += T('sum_duty', '{:g}'.format(round(v['duty'] * 100, 2)))
        r_eff = v.get('r_eff')
        if r_eff is not None and r_eff < r - 1e-6:
            f += '<br><span style="color:#b60">{}</span>'.format(T('sum_round_clamped', '{:g}'.format(round(r_eff, 4))))
    else:
        f = T('sum_amp', preset_name(key), a)
    info = T('sum_amp_line', '{:g}'.format(round(A, 4)), '{:g}'.format(round(H, 4))) + '<br>' + T('sum_period', '{:g}'.format(round(lam, 4)), '{:g}'.format(round(1 / lam, 5)),
             '{:g}'.format(round(v['length'] / lam, 3)))
    return f, info


def sweep_summary(v):
    key = v['preset']
    g = lambda x: '{:g}'.format(round(x, 4))
    lam = v['chirp_p0'] if key == 'chirp' else resolve_period(v)
    A, H = effective_amp(v, lam)
    L = v['length']
    cyc = sweep_phase(v, lam, L)
    if key == 'chirp':
        f = T('sum_chirp', preset_name(key), g(A), g(v['chirp_p0']), g(v['chirp_p1']), T('chm_' + v.get('chirp_mode', 'lin')))
        per = T('sum_cycles', g(cyc))
    elif v.get('mod_type', 'am') == 'fm':
        f = T('sum_mod_fm', g(A), g(lam), g(v['mod_period']), g(v['mod_index']))
        per = T('sum_period', g(lam), '{:g}'.format(round(1 / lam, 5)), g(L / lam))
    else:
        f = T('sum_mod_am', g(A), g(lam), g(v['mod_period']), g(v['mod_depth'] * 100))
        per = T('sum_period', g(lam), '{:g}'.format(round(1 / lam, 5)), g(L / lam))
    return f, T('sum_amp_line', g(A), g(H)) + '<br>' + per


# ================================================================ サイクロイド・インボリュート

def _ratio(R, r, maxden=60):
    """R / r を既約分数 p / q にする。複雑すぎるときは None。"""
    from fractions import Fraction
    f = Fraction(R / r).limit_denominator(maxden)
    if abs(float(f) - R / r) > 1e-6 * max(1.0, R / r):
        return None
    return f.numerator, f.denominator


def compute_cycloid(v):
    """サイクロイドの仲間。戻り値: (runs, 閉じた曲線か, 説明用の値)。山 1 つごとに 1 本のスプラインにする。"""
    typ = v['cyc_type']
    ppp = max(32, int(v['ppp']))                 # 山 1 つの点の数 (少ないと角ばって見える)
    if typ in ('cycloid', 'trochoid'):
        n = int(v['cyc_n'])
        if n < 1:
            raise ValueError(T('err_cyc_n'))
        if v['cyc_size'] == 'radius':
            r = v['cyc_r']
            d = r if typ == 'cycloid' else v['cyc_d']
            if r <= 0 or d <= 0:
                raise ValueError(T('err_cyc_r'))
            sx, sy = 1.0, 1.0
        else:
            k = 1.0 if typ == 'cycloid' else v['cyc_k']
            H, lam = v['cyc_h'], v['cyc_lam']
            if k <= 0 or H <= 0 or lam <= 0:
                raise ValueError(T('err_cyc_r'))
            r, d = 1.0, k
            sx, sy = lam / TWO_PI, H / (2 * k)      # 1 山の長さ λ、高さ H に伸び縮み
        if n * ppp > MAX_POINTS:
            raise ValueError(T('err_too_many', n))

        def pt(th):
            return (sx * (r * th - d * math.sin(th)), sy * d * (1 - math.cos(th)))
        runs = []
        for k_ in range(n):
            pts = [pt(TWO_PI * (k_ + i / float(ppp))) for i in range(ppp + 1)]
            runs.extend(('curve', c) for c in chunk_points(pts))
        info = dict(r=r * sx if v['cyc_size'] == 'radius' else None, d=d, n=n,
                    lam=TWO_PI * r * sx, h=2 * d * sy)
        return runs, False, info
    # 外・内サイクロイド (閉じた花の形)
    R, r = v['cyc_R'], v['cyc_r']
    d = v['cyc_d']
    if R <= 0 or r <= 0 or d <= 0:
        raise ValueError(T('err_cyc_r'))
    if typ == 'hypo' and r >= R:
        raise ValueError(T('err_cyc_hypo'))
    pq = _ratio(R, r)
    if pq is None:
        raise ValueError(T('err_cyc_ratio'))
    p, q = pq                                    # 山 p 個、円を q 周して閉じる
    if p * ppp > MAX_POINTS:
        raise ValueError(T('err_too_many', p))
    if typ == 'epi':
        a, sgn = R + r, -1.0
    else:
        a, sgn = R - r, 1.0

    def pt(th):
        w = a / r * th
        return (a * math.cos(th) + sgn * d * math.cos(w), a * math.sin(th) - d * math.sin(w))
    runs = []
    step = TWO_PI * q / p                        # 山 1 つ分の角度
    for k_ in range(p):
        pts = [pt(step * (k_ + i / float(ppp))) for i in range(ppp + 1)]
        runs.extend(('curve', c) for c in chunk_points(pts))
    return runs, True, dict(R=R, r=r, d=d, n=p, q=q)


def _inv(a):
    return math.tan(a) - a


def compute_involute(v):
    """インボリュート。曲線だけ、または歯車の歯形 (全周)。戻り値: (runs, 閉じた曲線か, 説明用の値)。"""
    ppp = max(32, int(v['ppp']))
    if v['inv_mode'] == 'curve':
        rb, re_ = v['inv_rb'], v['inv_rend']
        if rb <= 0 or re_ <= rb:
            raise ValueError(T('err_inv_r'))
        t1 = math.sqrt((re_ / rb) ** 2 - 1)
        n = max(ppp, int(ppp * t1))                # ほどいた角度 1 rad あたり ppp 点
        pts = [(rb * (math.cos(t) + t * math.sin(t)), rb * (math.sin(t) - t * math.cos(t)))
               for t in (t1 * i / float(n) for i in range(n + 1))]
        runs = [('curve', c) for c in chunk_points(pts)]
        if v.get('inv_base'):
            runs.append(('circle', [(0.0, 0.0), (rb, 0.0)]))
        return runs, False, dict(rb=rb, re=re_, deg=math.degrees(t1))
    m, z, al = v['inv_m'], int(v['inv_z']), v['inv_alpha']
    if m <= 0 or z < 6:
        raise ValueError(T('err_gear'))
    if not (math.radians(10) <= al <= math.radians(35)):
        raise ValueError(T('err_gear_alpha'))
    rp = m * z / 2.0                  # 基準円
    rb = rp * math.cos(al)            # 基礎円
    ra = rp + m                       # 歯先円
    rf = rp - 1.25 * m                # 歯底円
    if rf <= 0:
        raise ValueError(T('err_gear'))
    psi_b = math.pi / (2 * z) + _inv(al)      # 基礎円での歯の厚さの半分 (角度)

    def psi(r):                                # 半径 r での歯の厚さの半分 (角度)
        return psi_b - _inv(math.acos(min(1.0, rb / r)))
    if psi(ra) <= 0:
        raise ValueError(T('err_gear_tip'))
    r0 = max(rb, rf)
    pitch = TWO_PI / z

    def polar(r, a):
        return (r * math.cos(a), r * math.sin(a))

    nf = 12                  # 歯面 1 つの点の数 (歯が多いと全体が重くなるので控えめに)

    def flank(c, side, up):
        rs = [r0 + (ra - r0) * i / float(nf) for i in range(nf + 1)]
        if not up:
            rs.reverse()
        return [polar(r, c + side * psi(r)) for r in rs]
    runs = []
    for i in range(z):
        c = i * pitch
        # 歯の右 (時計回り側) の歯面を上る → 歯先の円弧 → 左の歯面を下る
        if rf < rb:
            runs.append(('line', [polar(rf, c - psi_b), polar(rb, c - psi_b)]))
        runs.extend(('curve', q) for q in chunk_points(flank(c, -1, True)))
        a0, a1 = c - psi(ra), c + psi(ra)
        runs.append(('arc', [polar(ra, a0), polar(ra, c), polar(ra, a1)]))
        runs.extend(('curve', q) for q in chunk_points(flank(c, 1, False)))
        if rf < rb:
            runs.append(('line', [polar(rb, c + psi_b), polar(rf, c + psi_b)]))
        # 歯底の円弧 (次の歯まで)
        b0 = c + (psi_b if rf < rb else psi(rf))
        b1 = c + pitch - (psi_b if rf < rb else psi(rf))
        runs.append(('arc', [polar(rf, b0), polar(rf, (b0 + b1) / 2), polar(rf, b1)]))
    # 歯車の追加要素 (外形のあとに置く。外形の線のつながりには加えない)
    bore = v.get('gear_bore', 0.0)
    if bore < 0:
        raise ValueError(T('err_bore_neg'))
    if bore >= 2 * rf:
        raise ValueError(T('err_bore_big', '{:g}'.format(round(2 * rf, 4))))
    if v.get('gear_thick', 0.0) < 0:
        raise ValueError(T('err_thick_neg'))
    o = (0.0, 0.0)
    if v.get('gear_pitch'):
        runs.append(('ccircle', [o, (rp, 0.0)]))           # ピッチ円 (作図線)
    if v.get('gear_circles'):
        for r_ in (ra, rf, rb):
            runs.append(('ccircle', [o, (r_, 0.0)]))       # 歯先円・歯底円・基礎円 (作図線)
    if bore > 0:
        runs.append(('circle', [o, (bore / 2.0, 0.0)]))    # 軸穴 (実線)
    if v.get('gear_center'):
        runs.append(('point', [o]))                        # 中心点
    return runs, True, dict(m=m, z=z, al=math.degrees(al), dp=2 * rp, da=2 * ra, df=2 * rf, db=2 * rb,
                            bore=bore, thick=v.get('gear_thick', 0.0), gdir=v.get('gear_dir', 'one'),
                            flip=bool(v.get('gear_flip')))


def compute_spiral(v):
    """螺旋。アルキメデス螺旋・対数螺旋 (平面) と、つる巻き線 (立体)。戻り値: (runs, 閉じた曲線か, 説明用の値)。"""
    typ = v['spi_type']
    r0, r1, N = v['spi_r0'], v['spi_r1'], v['spi_turns']
    if N <= 0:
        raise ValueError(T('err_spi_turns'))
    if r0 < 0 or r1 < 0 or (r0 == 0 and r1 == 0):
        raise ValueError(T('err_spi_r'))
    if typ == 'log' and (r0 <= 0 or r1 <= 0):
        raise ValueError(T('err_spi_log'))
    h = v['spi_height'] if typ == 'helix' else 0.0
    if typ == 'helix' and h < 0:
        raise ValueError(T('err_spi_height'))
    ppp = max(32, int(v['ppp']))               # 1 周の点の数
    n = max(16, int(math.ceil(N * ppp)))
    if n > MAX_POINTS:
        raise ValueError(T('err_too_many', round(N, 1)))
    th1 = TWO_PI * N

    def radius(u):                              # u: 0〜1
        if typ == 'log':
            return r0 * (r1 / r0) ** u
        return r0 + (r1 - r0) * u
    pts = []
    for i in range(n + 1):
        u = i / float(n)
        r, th = radius(u), th1 * u
        if typ == 'helix':
            pts.append((r * math.cos(th), r * math.sin(th), h * u))
        else:
            pts.append((r * math.cos(th), r * math.sin(th)))
    kind = 'curve3' if typ == 'helix' else 'curve'
    runs = [(kind, q) for q in chunk_points(pts)]
    pitch = h / N if typ == 'helix' else None
    wire = v.get('sweep_d', 0.0) if typ == 'helix' else 0.0
    if wire < 0:
        raise ValueError(T('err_sweep_neg'))
    if wire > 0 and not _in_sketch_edit():
        dmax = helix_wire_limit(r0, r1, N, h) * 0.999     # ちょうど触れる太さも作れないので、わずかに余裕をとる
        if wire > dmax:
            raise ValueError(T('err_sweep_fat', '{:g}'.format(math.floor(dmax * 100) / 100.0)))
    return runs, False, dict(typ=typ, r0=r0, r1=r1, N=N, h=h, pitch=pitch, wire=wire)


def helix_wire_limit(r0, r1, N, h):
    """つる巻き線を芯にした丸い線が、自分自身とぶつかり始める直径 (mm)。
    隣の巻きとの最短距離と、曲がりのきつさ (曲率半径の 2 倍) の小さい方。"""
    th1 = TWO_PI * N

    def pt(th):
        r = r0 + (r1 - r0) * th / th1
        return r * math.cos(th), r * math.sin(th), h * th / th1

    def dist(a, b):
        p, q = pt(a), pt(b)
        return math.sqrt((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 + (p[2] - q[2]) ** 2)

    best = float('inf')
    # 曲率半径 |P'|^3 / |P' x P''| (半径が場所で変わる円すい形もあるので全体を調べる)
    k, c = (r1 - r0) / th1, h / th1
    for i in range(201):
        r = r0 + (r1 - r0) * i / 200.0
        speed2 = r * r + k * k + c * c
        # P' = (k, r, c), P'' = (-r, 2k, 0) (半径方向・回転方向・高さ方向で表したもの)
        cross = math.sqrt((2 * k * c) ** 2 + (r * c) ** 2 + (2 * k * k + r * r) ** 2)
        if cross > 1e-12:
            best = min(best, 2.0 * speed2 ** 1.5 / cross)
    # 隣の巻きとの距離。狭くなるのは始めか終わりの 1 周なので、両端の 1 周から 1 周ほど先を調べる
    step = math.pi / 24
    for j in range(8):
        off = TWO_PI * j / 8.0
        for base, sgn in ((off, 1.0), (th1 - off, -1.0)):
            room = (th1 - base) if sgn > 0 else base
            end = min(3 * math.pi, room)
            if end <= math.pi:
                continue
            n = int(math.ceil((end - math.pi) / step))
            gaps = [math.pi + (end - math.pi) * i / n for i in range(n + 1)]
            ds = [dist(base, base + sgn * g) for g in gaps]
            for i in range(1, n + 1):
                if ds[i] > ds[i - 1] or (i < n and ds[i] > ds[i + 1]):
                    continue
                lo, hi = gaps[i - 1], gaps[min(i + 1, n)]      # 谷をはさんで絞り込む
                for _ in range(40):
                    a, b = lo + (hi - lo) / 3.0, hi - (hi - lo) / 3.0
                    if dist(base, base + sgn * a) < dist(base, base + sgn * b):
                        hi = b
                    else:
                        lo = a
                best = min(best, dist(base, base + sgn * (lo + hi) / 2.0))
    return best


def _fresnel_pts(A, L, n):
    """クロソイド (曲率 = s / A²) の点を、弧長 0〜L で n 等分して数値積分 (シンプソン) で求める。"""
    pts = [(0.0, 0.0)]
    x = y = 0.0
    ds = L / n
    f = lambda s_: (math.cos(s_ * s_ / (2 * A * A)), math.sin(s_ * s_ / (2 * A * A)))
    for i in range(n):
        a, b = i * ds, (i + 1) * ds
        fa, fm, fb = f(a), f((a + b) / 2), f(b)
        x += ds / 6.0 * (fa[0] + 4 * fm[0] + fb[0])
        y += ds / 6.0 * (fa[1] + 4 * fm[1] + fb[1])
        pts.append((x, y))
    return pts


def compute_clothoid(v):
    """クロソイド (緩和曲線)。曲率が長さに比例して増える。S 字は原点で点対称につなぐ。"""
    A, L = v['clo_A'], v['clo_L']
    if A <= 0 or L <= 0:
        raise ValueError(T('err_clo'))
    ppp = max(32, int(v['ppp']))
    tau = L * L / (2 * A * A)                   # 終点での接線の角度 (rad)
    if tau > 4 * math.pi:
        raise ValueError(T('err_clo_long', '{:g}'.format(round(A * math.sqrt(8 * math.pi), 3))))
    n = max(48, int(math.ceil(ppp * max(1.0, tau / (math.pi / 2)) * 2)))
    pts = _fresnel_pts(A, L, n)
    if v.get('clo_mode', 'one') == 's':
        neg = [(-x, -y) for x, y in reversed(pts[1:])]
        pts = neg + pts
    runs = [('curve', q) for q in chunk_points(pts)]
    R = A * A / L                               # 終点の曲率半径
    return runs, False, dict(A=A, L=L, R=R, deg=math.degrees(tau), s=v.get('clo_mode', 'one') == 's')


def compute_superellipse(v):
    """スーパー楕円 |x/a|^n + |y/b|^n = 1 (閉じた形)。4 分の 1 ずつのスプラインにする。"""
    W, H, nn = v['se_w'], v['se_h'], v['se_n']
    if W <= 0 or H <= 0:
        raise ValueError(T('err_se_size'))
    if nn <= 0:
        raise ValueError(T('err_se_n'))
    if v.get('gear_thick', 0.0) < 0:
        raise ValueError(T('err_thick_neg'))
    a, b = W / 2.0, H / 2.0
    q = max(24, int(v['ppp']))                  # 4 分の 1 周の点の数
    e = 2.0 / nn

    def pt(t):
        c, s_ = math.cos(t), math.sin(t)
        return (a * math.copysign(abs(c) ** e, c), b * math.copysign(abs(s_) ** e, s_))
    runs = []
    for k in range(4):
        # 角に近いところで点が粗くならないよう、t を両端で密にとる (n が大きいほど角が鋭い)
        seg = []
        for i in range(q + 1):
            u = i / float(q)
            w = 0.5 - 0.5 * math.cos(math.pi * u)
            seg.append(pt(math.pi / 2 * (k + w)))
        runs.extend(('curve', c) for c in chunk_points(seg))
    return runs, True, dict(W=W, H=H, n=nn, thick=v.get('gear_thick', 0.0), gdir=v.get('gear_dir', 'one'))


def _classic_int(v, k, lo=1):
    x = v[k]
    n = int(round(x))
    if abs(x - n) > 1e-9 or n < lo:
        raise ValueError(T('err_ck_int', T(k)))
    return n


def compute_classic(v):
    """定番曲線。なめらかに閉じる形は (None, 閉じた点列, info)、とがった点のある形は (runs, None, info)。"""
    kind = v.get('ck_kind', 'rose')
    a = v['ck_a']
    if a <= 0:
        raise ValueError(T('err_ck_size'))
    N = int(round(v['ck_count']))
    if N < 24 or N > 5000:
        raise ValueError(T('err_ck_count', 24, 5000))
    info = dict(kind=kind, a=a)
    P = math.pi

    def sample(fn, t0, t1, n):
        return [fn(t0 + (t1 - t0) * i / n) for i in range(n + 1)]

    def arcs(fn, cusps, n):
        """とがった点 (cusps: t の並び、最後は最初 + 周期) の間を、別々のスプラインにする。"""
        runs = []
        per = max(8, n // (len(cusps) - 1))
        for t0, t1 in zip(cusps, cusps[1:]):
            runs.extend(('curve', c) for c in chunk_points(sample(fn, t0, t1, per)))
        return runs

    if kind == 'rose':
        n, d = _classic_int(v, 'ck_n'), _classic_int(v, 'ck_d')
        g = math.gcd(n, d)
        n, d = n // g, d // g
        k = n / float(d)
        T1 = P * d if (n * d) % 2 == 1 else 2 * P * d          # 1 周して閉じるまでの θ
        petals = n if (n * d) % 2 == 1 else 2 * n
        info.update(n=n, d=d, petals=petals if d == 1 else None)
        seg = sample(lambda t: (a * math.cos(k * t) * math.cos(t), a * math.cos(k * t) * math.sin(t)), 0.0, T1, N)
        return None, seg, info
    if kind == 'liss2d':
        b = v['ck_b']
        if b <= 0:
            raise ValueError(T('err_ck_size'))
        p, q = _classic_int(v, 'ck_n'), _classic_int(v, 'ck_d')
        g = math.gcd(p, q)
        ph = v['ck_ph']
        info.update(b=b, p=p // g, q=q // g, ph=math.degrees(ph))
        seg = sample(lambda t: (a * math.sin(p * t + ph), b * math.sin(q * t)), 0.0, TWO_PI / g, N)
        return None, seg, info
    if kind == 'limacon':
        b = v['ck_b']
        if b < 0:
            raise ValueError(T('err_ck_b'))
        info.update(b=b)
        fn = lambda t: ((b + a * math.cos(t)) * math.cos(t), (b + a * math.cos(t)) * math.sin(t))
        if abs(b - a) < 1e-9:                                  # b = a はカージオイド (θ = π でとがる)
            return arcs(fn, [P, 3 * P], N), None, info
        return None, sample(fn, 0.0, TWO_PI, N), info
    if kind == 'cardioid':
        fn = lambda t: (a * (1 + math.cos(t)) * math.cos(t), a * (1 + math.cos(t)) * math.sin(t))
        return arcs(fn, [P, 3 * P], N), None, info
    if kind == 'astroid':
        fn = lambda t: (a * math.cos(t) ** 3, a * math.sin(t) ** 3)
        return arcs(fn, [0, P / 2, P, 1.5 * P, 2 * P], N), None, info
    if kind == 'lemniscate':
        def fn(t):
            s_ = math.sin(t)
            den = 1 + s_ * s_
            return a * math.cos(t) / den, a * s_ * math.cos(t) / den
        return None, sample(fn, 0.0, TWO_PI, N), info
    if kind == 'nephroid':
        fn = lambda t: (a * (3 * math.cos(t) - math.cos(3 * t)), a * (3 * math.sin(t) - math.sin(3 * t)))
        return arcs(fn, [0, P, 2 * P], N), None, info
    raise ValueError(T('err_unknown'))


def classic_to_formula(v):
    """定番曲線と同じ形のカスタム式 (極座標で書ける曲線は極座標)。"""
    G = _g
    kind = v.get('ck_kind', 'rose')
    _r, seg, info = compute_classic(v)
    a = G(v['ck_a'])
    n = min(5000, int(round(v['ck_count'])) + 1)
    if kind == 'rose':
        T1 = 'pi*{}'.format(info['d']) if (info['n'] * info['d']) % 2 == 1 else '2*pi*{}'.format(info['d'])
        k = G(info['n'] / float(info['d']))
        return dict(custom_mode='polar', expr_r='{}*cos({}*t)'.format(a, k), t_start='0', t_end=T1, count=n, closed=True)
    if kind == 'cardioid':
        return dict(custom_mode='polar', expr_r='{}*(1+cos(t))'.format(a), t_start='0', t_end='2*pi', count=n, closed=True)
    if kind == 'limacon':
        return dict(custom_mode='polar', expr_r='{}+{}*cos(t)'.format(G(v['ck_b']), a), t_start='0', t_end='2*pi',
                    count=n, closed=True)
    if kind == 'liss2d':
        return dict(expr_px='{}*sin({}*t+{})'.format(a, info['p'], G(v['ck_ph'])),
                    expr_py='{}*sin({}*t)'.format(G(v['ck_b']), info['q']), t_start='0', t_end='2*pi',
                    count=n, closed=True)
    if kind == 'astroid':
        return dict(expr_px='{}*cos(t)**3'.format(a), expr_py='{}*sin(t)**3'.format(a), t_start='0', t_end='2*pi',
                    count=n, closed=True)
    if kind == 'lemniscate':
        return dict(expr_px='{}*cos(t)/(1+sin(t)**2)'.format(a), expr_py='{}*sin(t)*cos(t)/(1+sin(t)**2)'.format(a),
                    t_start='0', t_end='2*pi', count=n, closed=True)
    return dict(expr_px='{}*(3*cos(t)-cos(3*t))'.format(a), expr_py='{}*(3*sin(t)-sin(3*t))'.format(a),
                t_start='0', t_end='2*pi', count=n, closed=True)


_last_ck = None


def apply_classic_defaults():
    """定番曲線の種類を選んだら、その曲線の代表的な値を入れる (同じ種類への 2 回目の通知は無視)。"""
    global _loading, _last_ck
    try:
        kind = CLASSIC_KEYS[_selected_index(_inp['ck_kind'])]
    except Exception:
        return
    now = time.time()
    if _last_ck and _last_ck[0] == kind and now - _last_ck[1] < 0.4:
        return                              # 1 回選んでも通知が 2 回来ることがある
    _last_ck = (kind, now)
    prev = _loading
    _loading = True
    try:
        for k, e in CLASSIC_DEF[kind].items():
            w = _inp.get(k)
            if w is not None:
                w.expression = e
    finally:
        _loading = prev
    log('classic: ' + kind)


def update_ck_desc(kind):
    _set_text('ck_desc', '<b>{}</b><br>{}'.format(T('ckf_' + kind), T('ckd_' + kind)))


# ---------------------------------------------------------------- 工業曲線

_CAM_TABLES = {}


def _cam_accel(law, T):
    """変形台形・変形正弦の加速度の形 (最大を 1 とする)。"""
    if law == 'mtrap':
        if T < 0.125:
            return math.sin(4 * math.pi * T)
        if T < 0.375:
            return 1.0
        if T < 0.625:
            return math.cos(4 * math.pi * (T - 0.375))
        if T < 0.875:
            return -1.0
        return -math.sin(4 * math.pi * (1 - T))
    # msine
    if T < 0.125:
        return math.sin(4 * math.pi * T)
    if T < 0.875:
        return math.cos(4 * math.pi / 3 * (T - 0.125))
    return -math.sin(4 * math.pi * (1 - T))


def _cam_table(law):
    """加速度を 2 回積分した変位の表 (0〜1 を 1 に正規化)。一度作ったら使い回す。"""
    tab = _CAM_TABLES.get(law)
    if tab:
        return tab
    N = 8000
    h = 1.0 / N
    v = s_ = 0.0
    S = [0.0]
    a0 = _cam_accel(law, 0.0)
    for i in range(1, N + 1):
        a1 = _cam_accel(law, i * h)
        v_new = v + (a0 + a1) * h / 2
        s_ += (v + v_new) * h / 2
        v, a0 = v_new, a1
        S.append(s_)
    S = [x / S[-1] for x in S]
    _CAM_TABLES[law] = S
    return S


def cam_s(law, u):
    """運動曲線の変位 s(u) (u, s とも 0〜1)。"""
    u = min(1.0, max(0.0, u))
    if law == 'shm':
        return (1 - math.cos(math.pi * u)) / 2
    if law == 'cycloid':
        return u - math.sin(2 * math.pi * u) / (2 * math.pi)
    tab = _cam_table(law)
    x = u * (len(tab) - 1)
    i = min(int(x), len(tab) - 2)
    f = x - i
    return tab[i] * (1 - f) + tab[i + 1] * f


def _ik_int(v, k, lo=1):
    x = v[k]
    n = int(round(x))
    if abs(x - n) > 1e-9 or n < lo:
        raise ValueError(T('err_ck_int', T(k)))
    return n


def compute_indus(v):
    """工業曲線。runs (スプライン・折れ線) と info を返す。"""
    kind = v.get('ik_kind', 'cam')
    info = dict(kind=kind)
    if kind == 'cam':
        law, pat = v.get('ik_law', 'cycloid'), v.get('ik_pat', 'rdr')
        h, L = v['ik_h'], v['ik_L']
        if h <= 0 or L <= 0:
            raise ValueError(T('err_ik_pos'))
        n = int(round(v['ik_count']))
        if n < 8 or n > 2000:
            raise ValueError(T('err_ck_count', 8, 2000))
        info.update(law=law, pat=pat, h=h, L=L)

        def seg(x0, x1, up):
            pts = []
            for i in range(n + 1):
                u = i / float(n)
                s_ = cam_s(law, u)
                pts.append((x0 + (x1 - x0) * u, h * (s_ if up else 1 - s_)))
            return [('curve', c) for c in chunk_points(pts)]

        if pat == 'rise':
            return seg(0.0, L, True), info
        r, d = v['ik_rise'] / 100.0, v['ik_dwell'] / 100.0
        if r <= 0 or d < 0 or r + d >= 1:
            raise ValueError(T('err_ik_ratio'))
        x1, x2 = L * r, L * (r + d)
        info.update(rise=r * 100, dwell=d * 100, ret=(1 - r - d) * 100)
        runs = seg(0.0, x1, True)
        if d > 0:
            runs.append(('line', [(x1, h), (x2, h)]))
        runs += seg(x2, L, False)
        return runs, info
    t = v['ik_t']
    if t < 0:
        raise ValueError(T('err_ik_t'))
    if kind == 'rack':
        m, z, a = v['ik_m'], _ik_int(v, 'ik_z'), v['ik_pa']
        if m <= 0:
            raise ValueError(T('err_ik_pos'))
        if not (math.radians(5) <= a <= math.radians(35)):
            raise ValueError(T('err_ik_pa'))
        p = math.pi * m
        ha, hf = m, 1.25 * m
        tip, root = p / 4 - ha * math.tan(a), p / 4 + hf * math.tan(a)
        if tip <= 0:
            raise ValueError(T('err_ik_pa'))
        pts = [(0.0, -hf)]
        for k in range(z):
            c = k * p + p / 2
            pts += [(c - root, -hf), (c - tip, ha), (c + tip, ha), (c + root, -hf)]
        pts.append((z * p, -hf))
        info.update(m=m, z=z, a=math.degrees(a), p=p, depth=ha + hf, t=t)
        if t > 0:
            pts += [(z * p, -hf - t), (0.0, -hf - t), (0.0, -hf)]
        return [('line', pts)], info
    # thread: x がねじの軸方向、y が半径方向 (谷を 0)
    typ, side = v.get('ik_thr', 'metric'), v.get('ik_side', 'ext')
    P, n = v['ik_p'], _ik_int(v, 'ik_n')
    if P <= 0:
        raise ValueError(T('err_ik_pos'))
    if typ == 'metric':
        H = math.sqrt(3) / 2 * P
        d = 5 * H / 8                         # 基準山形の山の高さ
        tip_w, root_w = (P / 8, P / 4) if side == 'ext' else (P / 4, P / 8)
        run = d * math.tan(math.radians(30))
    else:
        d = P / 2                             # 台形ねじの基準山形 (すきまを含めない)
        run = d * math.tan(math.radians(15))
        tip_w = root_w = (P - 2 * run) / 2
    sg = 1.0 if side == 'ext' else -1.0       # めねじは山が反対 (内) 向き
    pts = [(0.0, 0.0)]
    x = 0.0
    for _k in range(n):
        x += root_w / 2
        pts.append((x, 0.0))
        x += run
        pts.append((x, sg * d))
        x += tip_w
        pts.append((x, sg * d))
        x += run
        pts.append((x, 0.0))
        x += root_w / 2
        pts.append((x, 0.0))
    # 同じ高さの点が続くところは 1 本の線にまとめる
    clean = [pts[0]]
    for q in pts[1:]:
        if len(clean) >= 2 and abs(clean[-1][1] - q[1]) < 1e-12 and abs(clean[-2][1] - q[1]) < 1e-12:
            clean[-1] = q
        elif abs(clean[-1][0] - q[0]) > 1e-12 or abs(clean[-1][1] - q[1]) > 1e-12:
            clean.append(q)
    pts = clean
    info.update(typ=typ, side=side, P=P, n=n, depth=d, t=t)
    if t > 0:
        pts += [(x, -sg * t), (0.0, -sg * t), (0.0, 0.0)]
    return [('line', pts)], info


def indus_summary(info):
    g = lambda x: '{:g}'.format(round(x, 4))
    kind = info['kind']
    if kind == 'cam':
        f = T('sum_ik_cam', T('il_' + info['law']), T('ip_' + info['pat']), g(info['h']), g(info['L']))
        if info['pat'] == 'rdr':
            f += T('sum_ik_ratio', g(info['rise']), g(info['dwell']), g(info['ret']))
        return f
    if kind == 'rack':
        f = T('sum_ik_rack', g(info['m']), info['z'], g(info['a']), g(info['p']), g(info['depth']))
    else:
        f = T('sum_ik_thread', T('it_' + info['typ']), T('is_' + info['side']), g(info['P']), info['n'], g(info['depth']))
    if info['t'] > 0:
        f += T('sum_ik_closed', g(info['t']))
    return f


_last_ik = None


def apply_indus_defaults():
    """工業曲線の種類を選んだら、代表的な値を入れる (同じ種類への 2 回目の通知は無視)。"""
    global _loading, _last_ik
    try:
        kind = INDUS_KEYS[_selected_index(_inp['ik_kind'])]
    except Exception:
        return
    now = time.time()
    if _last_ik and _last_ik[0] == kind and now - _last_ik[1] < 0.4:
        return
    _last_ik = (kind, now)
    prev = _loading
    _loading = True
    try:
        for k, e in INDUS_DEF[kind].items():
            w = _inp.get(k)
            if w is not None:
                w.expression = e
    finally:
        _loading = prev
    log('indus: ' + kind)


def update_ik_desc(st):
    kind = st.get('ik_kind', 'cam')
    sub = st.get('ik_law', 'cycloid') if kind == 'cam' else (st.get('ik_thr', 'metric') if kind == 'thread' else '')
    text = '<b>{}</b><br>{}'.format(T('ik_' + kind), T('ikd_' + kind))
    if sub:
        text += '<br>' + T('ikd_' + sub)
    _set_text('ik_desc', text)


CURVE_FUNCS = {'cycloid': lambda v: compute_cycloid(v), 'involute': lambda v: compute_involute(v),
               'spiral': lambda v: compute_spiral(v), 'clothoid': lambda v: compute_clothoid(v),
               'superellipse': lambda v: compute_superellipse(v)}


def _extrude_line(info):
    g = lambda x: '{:g}'.format(round(x, 4))
    if info.get('thick', 0) > 0:
        if _in_sketch_edit():
            return '<br><span style="color:#b60">{}</span>'.format(T('sum_extrude_off'))
        return '<br>' + T('sum_extrude', g(info['thick']), T('gd_' + info['gdir']))
    return ''


def _sweep_line(info):
    if info.get('wire', 0) > 0:
        if _in_sketch_edit():
            return '<br><span style="color:#b60">{}</span>'.format(T('sum_sweep_off'))
        return '<br>' + T('sum_sweep', '{:g}'.format(round(info['wire'], 4)))
    return ''


def curve_summary(v, info):
    key = v['preset']
    g = lambda x: '{:g}'.format(round(x, 4))
    if key == 'spiral':
        if info['typ'] == 'helix':
            f = T('sum_helix', g(info['r0']), g(info['r1']), g(info['N']), g(info['h']), g(info['pitch']))
            return f + _sweep_line(info)
        return T('sum_spiral', T('sp_' + info['typ']), g(info['r0']), g(info['r1']), g(info['N']))
    if key == 'clothoid':
        f = T('sum_clothoid', g(info['A']), g(info['L']), g(info['R']), g(info['deg']))
        if info['s']:
            f += T('sum_clothoid_s')
        return f
    if key == 'superellipse':
        return T('sum_se', g(info['W']), g(info['H']), g(info['n'])) + _extrude_line(info)
    if key == 'cycloid':
        typ = v['cyc_type']
        name = T('cy_' + typ)
        if typ in ('epi', 'hypo'):
            f = T('sum_cyc_flower', name, g(info['R']), g(info['r']), g(info['d']), info['n'])
        else:
            f = T('sum_cyc_wave', name, g(info['h']), g(info['lam']), info['n'])
        return f
    if v['inv_mode'] == 'curve':
        return T('sum_inv_curve', g(info['rb']), g(info['re']), g(info['deg']))
    f = T('sum_gear', g(info['m']), info['z'], g(info['al']), g(info['dp']), g(info['da']), g(info['df']), g(info['db']))
    if info.get('bore'):
        f += '<br>' + T('sum_bore', g(info['bore']))
    return f + _extrude_line(info)


def classic_summary(info):
    g = lambda x: '{:g}'.format(round(x, 4))
    kind = info['kind']
    f = T('sum_classic', T('ck_' + kind), g(info['a']))
    if kind == 'rose':
        f += T('sum_ck_rose', info['n'], info['d']) + (T('sum_ck_petals', info['petals']) if info.get('petals') else '')
    elif kind == 'liss2d':
        f += T('sum_ck_liss', g(info['b']), info['p'], info['q'], g(info['ph']))
    elif kind == 'limacon':
        f += T('sum_ck_lim', g(info['b']))
    return f


def curve_to_formula(v):
    """サイクロイド・インボリュート曲線と同じ形のパラメトリック式。歯車は対象外。"""
    key = v['preset']
    G = _g
    if key == 'classic':
        return classic_to_formula(v)
    if key == 'spiral':
        typ = v['spi_type']
        compute_spiral(dict(v, sweep_d=0.0))   # 値の確認 (線の太さは式には関係しない)
        r0, r1, N = v['spi_r0'], v['spi_r1'], v['spi_turns']
        t1 = TWO_PI * N
        if typ == 'helix':                     # 3D の式 (z はスケッチの面から垂直)
            r = '({}+{}*t)'.format(G(r0), G((r1 - r0) / t1))
            return dict(custom_mode='param3', expr_px='{}*cos(t)'.format(r), expr_py='{}*sin(t)'.format(r),
                        expr_pz='{}*t'.format(G(v['spi_height'] / t1)), t_start='0', t_end=G(t1),
                        count=min(5000, int(N * max(32, int(v['ppp']))) + 1), closed=False)
        if typ == 'log':
            r = '{}*exp({}*t)'.format(G(r0), G(math.log(r1 / r0) / t1))
        else:
            r = '({}+{}*t)'.format(G(r0), G((r1 - r0) / t1))
        return dict(expr_px='{}*cos(t)'.format(r), expr_py='{}*sin(t)'.format(r), t_start='0', t_end=G(t1),
                    count=min(5000, int(N * max(32, int(v['ppp']))) + 1), closed=False)
    if key == 'clothoid':
        raise ValueError(T('err_no_formula_clo'))
    if key == 'superellipse':
        compute_superellipse(v)
        a, b, e = v['se_w'] / 2.0, v['se_h'] / 2.0, 2.0 / v['se_n']
        return dict(expr_px='{}*sign(cos(t))*abs(cos(t))**{}'.format(G(a), G(e)),
                    expr_py='{}*sign(sin(t))*abs(sin(t))**{}'.format(G(b), G(e)),
                    t_start='0', t_end='2*pi', count=min(5000, 4 * max(24, int(v['ppp'])) * 2), closed=True)
    if key == 'involute':
        if v['inv_mode'] != 'curve':
            raise ValueError(T('err_no_formula_gear'))
        rb, re_ = v['inv_rb'], v['inv_rend']
        t1 = math.sqrt((re_ / rb) ** 2 - 1)
        return dict(expr_px='{0}*(cos(t)+t*sin(t))'.format(G(rb)), expr_py='{0}*(sin(t)-t*cos(t))'.format(G(rb)),
                    t_start='0', t_end=G(t1), count=max(50, int(v['ppp'] * t1 * 2)), closed=False)
    typ = v['cyc_type']
    _, closed, info = compute_cycloid(v)
    if typ in ('cycloid', 'trochoid'):
        if v['cyc_size'] == 'radius':
            r = v['cyc_r']
            d = r if typ == 'cycloid' else v['cyc_d']
            px = '{0}*t-{1}*sin(t)'.format(G(r), G(d))
            py = '{0}*(1-cos(t))'.format(G(d))
        else:
            k = 1.0 if typ == 'cycloid' else v['cyc_k']
            sx, sy = v['cyc_lam'] / TWO_PI, v['cyc_h'] / (2 * k)
            px = '{0}*(t-{1}*sin(t))'.format(G(sx), G(k))
            py = '{0}*(1-cos(t))'.format(G(sy * k))
        n = int(v['cyc_n'])
        return dict(expr_px=px, expr_py=py, t_start='0', t_end='2*pi*{}'.format(n),
                    count=min(5000, n * max(24, int(v['ppp'])) + 1), closed=False)
    R, r, d = v['cyc_R'], v['cyc_r'], v['cyc_d']
    if typ == 'epi':
        a = R + r
        px = '{0}*cos(t)-{1}*cos({2}*t)'.format(G(a), G(d), G(a / r))
    else:
        a = R - r
        px = '{0}*cos(t)+{1}*cos({2}*t)'.format(G(a), G(d), G(a / r))
    py = '{0}*sin(t)-{1}*sin({2}*t)'.format(G(a), G(d), G(a / r))
    return dict(expr_px=px, expr_py=py, t_start='0', t_end='2*pi*{}'.format(info['q']),
                count=min(5000, info['n'] * max(24, int(v['ppp'])) + 1), closed=True)


# ================================================================ 作図

def _p3(x, y, z=0.0):
    return adsk.core.Point3D.create(x / 10.0, y / 10.0, z / 10.0)   # mm -> cm


def _same(sp, x, y, z=0.0):
    g = sp.geometry
    return abs(g.x - x / 10.0) < 1e-7 and abs(g.y - y / 10.0) < 1e-7 and abs(g.z - z / 10.0) < 1e-7


def _join(keep, other):
    """同じ位置の 2 点を 1 点にまとめる (線をつなげる)。"""
    try:
        if keep.merge(other):
            return keep
    except Exception:
        pass
    return other


def draw_runs(sketch, runs, base_y=None, made=None, mp=None, progress=None):
    """runs を順につなげて描く。base_y を指定すると底辺で閉じてプロファイルにする。"""
    if made is None:
        made = []
    if mp is None:
        mp = _ident
    src = runs
    runs = map_runs(runs, mp)
    curves = sketch.sketchCurves
    lines = curves.sketchLines
    first_sp = last_sp = None
    sketch.isComputeDeferred = True
    try:
        for kind, pts in runs:
            if kind == 'point':                        # 中心点
                made.append(sketch.sketchPoints.add(_p3(*pts[0])))
                continue
            if len(pts) < 2:
                continue
            if kind in ('circle', 'ccircle'):          # ほかの線とはつながない (基礎円・ピッチ円・軸穴など)
                (cx, cy), (px, py) = pts
                c = curves.sketchCircles.addByCenterRadius(_p3(cx, cy), math.hypot(px - cx, py - cy) / 10.0)
                if kind == 'ccircle':
                    c.isConstruction = True             # 作図線: 押し出しの形を分けない
                made.append(c)
                continue
            if kind == 'arc':
                arc = curves.sketchArcs.addByThreePoints(_p3(*pts[0]), _p3(*pts[1]), _p3(*pts[2]))
                made.append(arc)
                if progress and len(made) % 20 == 0:
                    progress(len(made))
                s_sp, e_sp = arc.startSketchPoint, arc.endSketchPoint
                if not _same(s_sp, *pts[0]):            # 円弧の向きが逆に作られたとき
                    s_sp, e_sp = e_sp, s_sp
                if last_sp is not None and _same(last_sp, *pts[0]):
                    s_sp = _join(last_sp, s_sp)
            elif kind in ('curve', 'curve3') and len(pts) >= 3:
                coll = adsk.core.ObjectCollection.create()
                for q in pts:
                    coll.add(_p3(*q))            # つる巻き線は (x, y, z)
                spl = curves.sketchFittedSplines.add(coll)
                made.append(spl)
                if progress:
                    progress(len(made))
                s_sp, e_sp = spl.startSketchPoint, spl.endSketchPoint
                if last_sp is not None and _same(last_sp, *pts[0]):
                    s_sp = _join(last_sp, s_sp)
                    e_sp = spl.endSketchPoint
            else:
                if last_sp is not None and _same(last_sp, *pts[0]):
                    start = last_sp
                else:
                    start = _p3(*pts[0])
                prev = None
                s_sp = None
                for q in pts[1:]:
                    ln = lines.addByTwoPoints(prev.endSketchPoint if prev else start, _p3(*q))
                    made.append(ln)
                    if progress and len(made) % 20 == 0:
                        progress(len(made))
                    if prev is None:
                        s_sp = ln.startSketchPoint
                    prev = ln
                e_sp = prev.endSketchPoint
            if first_sp is None:
                first_sp = s_sp
            last_sp = e_sp

        if base_y is None and first_sp is not None and last_sp is not None and first_sp != last_sp:
            # 閉じた形 (花の形・歯車など): 終わりの点を始めの点にまとめる
            try:
                # 高さ (z) も比べる (つる巻き線は始めと終わりが真上・真下に重なることがある)
                if first_sp.geometry.distanceTo(last_sp.geometry) < 1e-7:
                    _join(first_sp, last_sp)
            except Exception:
                pass
        if base_y is not None and first_sp is not None:
            x_first = src[0][1][0][0]
            x_last = src[-1][1][-1][0]
            l1 = lines.addByTwoPoints(last_sp, _p3(*mp(x_last, base_y)))
            l2 = lines.addByTwoPoints(l1.endSketchPoint, _p3(*mp(x_first, base_y)))
            l3 = lines.addByTwoPoints(l2.endSketchPoint, first_sp)
            made.extend([l1, l2, l3])
    finally:
        sketch.isComputeDeferred = False


def draw_closed_custom(sketch, seg, curve_type, made=None, mp=None):
    if made is None:
        made = []
    if mp is None:
        mp = _ident
    curves = sketch.sketchCurves
    pts = [_p3(*_mp_pt(mp, q)) for q in seg]
    if pts[0].distanceTo(pts[-1]) < 1e-6:
        pts.pop()
    sketch.isComputeDeferred = True
    try:
        if curve_type == 'spline':
            coll = adsk.core.ObjectCollection.create()
            for p in pts:
                coll.add(p)
            spl = curves.sketchFittedSplines.add(coll)
            spl.isClosed = True
            made.append(spl)
        else:
            lines = curves.sketchLines
            first = prev = lines.addByTwoPoints(pts[0], pts[1])
            made.append(first)
            for p in pts[2:]:
                prev = lines.addByTwoPoints(prev.endSketchPoint, p)
                made.append(prev)
            made.append(lines.addByTwoPoints(prev.endSketchPoint, first.startSketchPoint))
    finally:
        sketch.isComputeDeferred = False


IDENTITY_MAP = (0.0, 0.0, 1.0, 0.0, 0.0, 1.0)


def _ident(x, y):
    return x, y


def mapper(m):
    """(ox, oy, ux, uy, vx, vy) から、波形の (x, y) mm をスケッチの (x, y) mm に移す関数を作る。"""
    ox, oy, ux, uy, vx, vy = m
    return lambda x, y: (ox + x * ux + y * vx, oy + x * uy + y * vy)


def _mp_pt(mp, q):
    """(x, y) または (x, y, z) を移す。z (スケッチの面からの高さ) はそのまま。"""
    if len(q) == 3:
        return mp(q[0], q[1]) + (q[2],)
    return mp(q[0], q[1])


def map_runs(runs, mp):
    return [(k, [_mp_pt(mp, q) for q in p]) for k, p in runs]


def _v(a, b):
    return (b.x - a.x, b.y - a.y, b.z - a.z)


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _norm(a):
    l = math.sqrt(_dot(a, a)) or 1.0
    return (a[0] / l, a[1] / l, a[2] / l)


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


_last_dirs = None   # 直前に計算した (波の進む向き, 振れる向き) のモデル座標のベクトル


def make_mapping(sketch, st, face=None, click=None):
    """描く向き (モデルの軸 / スケッチの軸)・回転・反転と基準点 (面の中心 / クリック位置 / 原点) から、
    波形座標 → スケッチ座標の一次変換 (ox, oy, ux, uy, vx, vy) を作る。長さは mm。"""
    global _last_dirs
    axes, anchor = st.get('axes', 'sketch'), st.get('anchor', 'origin')
    P = adsk.core.Point3D.create
    s2m, m2s = sketch.sketchToModelSpace, sketch.modelToSketchSpace
    o = s2m(P(0, 0, 0))
    sx = _norm(_v(o, s2m(P(1, 0, 0))))
    sy = _norm(_v(o, s2m(P(0, 1, 0))))
    n = _norm(_cross(sx, sy))
    if axes == 'model':
        a = [abs(c) for c in n]
        if a[2] >= a[0] and a[2] >= a[1]:
            u, v = (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)      # XY 面に近い
        elif a[1] >= a[0]:
            u, v = (1.0, 0.0, 0.0), (0.0, 0.0, 1.0)      # XZ 面に近い
        else:
            u, v = (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)      # YZ 面に近い
        u = _norm(tuple(u[i] - n[i] * _dot(u, n) for i in range(3)))
        v = tuple(v[i] - n[i] * _dot(v, n) for i in range(3))
        v = _norm(tuple(v[i] - u[i] * _dot(v, u) for i in range(3)))
    else:
        u, v = sx, sy
    rot = str(st.get('rot', '0'))
    neg = lambda w: (-w[0], -w[1], -w[2])
    if rot == '90':
        u, v = v, neg(u)
    elif rot == '180':
        u, v = neg(u), neg(v)
    elif rot == '270':
        u, v = neg(v), u
    if st.get('flip'):
        v = neg(v)
    _last_dirs = (u, v)
    c = o
    target = None
    if anchor == 'center' and face is not None:
        target = face.centroid
    elif anchor == 'click' and click is not None:
        target = click
    if target is not None:
        d = _dot(_v(o, target), n)
        c = P(target.x - n[0] * d, target.y - n[1] * d, target.z - n[2] * d)   # スケッチ平面へ下ろす
    cs = m2s(c)
    us = m2s(P(c.x + u[0], c.y + u[1], c.z + u[2]))
    vs = m2s(P(c.x + v[0], c.y + v[1], c.z + v[2]))
    m = (cs.x * 10.0, cs.y * 10.0, us.x - cs.x, us.y - cs.y, vs.x - cs.x, vs.y - cs.y)
    log('mapping axes={} anchor={} rot={} flip={} sketch_origin_model=({:.4g},{:.4g},{:.4g}) normal=({:.3g},{:.3g},{:.3g}) '
        'anchor_model={} -> map={}'.format(axes, anchor, rot, st.get('flip'), o.x, o.y, o.z, n[0], n[1], n[2],
                                          None if target is None else '({:.4g},{:.4g},{:.4g})'.format(target.x, target.y, target.z),
                                          tuple(round(x, 5) for x in m)))
    return m


def axis_label(w):
    """ベクトルをモデルの軸の名前で表す (+X など)。軸と平行でなければ成分で表す。"""
    for i, name in enumerate('XYZ'):
        if abs(abs(w[i]) - 1.0) < 1e-6:
            return ('+' if w[i] > 0 else '−') + name
    return '({:.2f}, {:.2f}, {:.2f})'.format(*w)


def dir_text():
    if not _last_dirs:
        return T('dir_info', T('dir_unknown'), '')
    return T('dir_info', axis_label(_last_dirs[0]), axis_label(_last_dirs[1]))


def _selected_click():
    sel = _inp.get('plane')
    try:
        if sel and sel.selectionCount > 0:
            return sel.selection(0).point
    except Exception:
        pass
    return None


def _selected_face():
    sel = _inp.get('plane')
    try:
        if sel and sel.selectionCount > 0:
            return adsk.fusion.BRepFace.cast(sel.selection(0).entity)
    except Exception:
        pass
    return None


def current_mapping(sketch, st):
    """今描くときの変換。既存の曲線の編集では、作ったときの変換をそのまま使う。"""
    edit_sk = _edit_sketch()
    if edit_sk is not None and sketch.entityToken == edit_sk.entityToken:
        m = _edit['state'].get('_map')
        return tuple(m) if m and len(m) == 6 else IDENTITY_MAP
    if _editing_sketch() is not None:
        return make_mapping(sketch, st, None)
    face = _selected_face()
    if face is not None:
        try:
            fc = face.centroid
            log('selected face centroid=({:.4g},{:.4g},{:.4g})'.format(fc.x, fc.y, fc.z))
        except Exception:
            log_exc('face.centroid')
    return make_mapping(sketch, st, face, _selected_click())


def sketch_strips(runs, closed_seg, base_y, mp):
    """プレビュー用の折れ線 (スケッチ座標 mm) のリスト。"""
    if closed_seg is not None:
        p = [_mp_pt(mp, q) for q in closed_seg]
        return [p + p[:1]]
    strips = []
    for k, p in map_runs(runs, mp):
        q = run_points(k, p)
        if len(q) < 2:
            continue
        if strips and abs(strips[-1][-1][0] - q[0][0]) < 1e-9 and abs(strips[-1][-1][1] - q[0][1]) < 1e-9:
            strips[-1] = strips[-1] + q[1:]      # つながっている線は 1 本の折れ線にする
        else:
            strips.append(list(q))
    if base_y is not None and runs:
        x0, x1 = runs[0][1][0][0], runs[-1][1][-1][0]
        strips.append([mp(*runs[-1][1][-1]), mp(x1, base_y), mp(x0, base_y), mp(*runs[0][1][0])])
    return strips


def _editing_sketch():
    design = adsk.fusion.Design.cast(_app.activeProduct)
    if not design:
        return None
    return adsk.fusion.Sketch.cast(design.activeEditObject)


def _in_sketch_edit():
    """スケッチを編集している最中か (分からないときは False)。"""
    try:
        return _editing_sketch() is not None
    except Exception:
        return False


def _curve_of_body(entity):
    """関数カーブがスイープで作ったボディ (またはその曲面) なら、芯の曲線を返す。芯はボディの中に隠れて選びにくいため。
    平らな面は「描く平面」として選ばれることがあるので、編集の対象にしない。"""
    body = adsk.fusion.BRepBody.cast(entity)
    if not body:
        face = adsk.fusion.BRepFace.cast(entity)
        if not face or adsk.core.Plane.cast(face.geometry):
            return None
        body = face.body
    a = body.attributes.itemByName(ATTR_GROUP, 'body_gid')
    if not a:
        return None
    design = adsk.fusion.Design.cast(_app.activeProduct)
    for g in design.findAttributes(ATTR_GROUP, 'gid'):
        if g.value == a.value and g.parent is not None and adsk.fusion.SketchCurve.cast(g.parent):
            return g.parent
    return None


def _curve_of_point(point):
    """スプラインの通過点なら、そのスプラインを返す (点には印が付いていないため)。"""
    for spl in point.parentSketch.sketchCurves.sketchFittedSplines:
        if spl.attributes.itemByName(ATTR_GROUP, 'gid') and any(q == point for q in spl.fitPoints):
            return spl
    return None


def edit_info_of(entity):
    """関数カーブで作った曲線 (またはスイープしたボディ) なら {'gid', 'sketch', 'state'} を返す。"""
    try:
        # 曲線だけでなく、歯車の中心点などのスケッチ点を選んでも編集できるようにする
        curve = adsk.fusion.SketchCurve.cast(entity)
        if not curve:
            point = adsk.fusion.SketchPoint.cast(entity)
            if point and not point.attributes.itemByName(ATTR_GROUP, 'gid'):
                curve = _curve_of_point(point)
            else:
                curve = point or _curve_of_body(entity)
        if not curve:
            return None
        a = curve.attributes.itemByName(ATTR_GROUP, 'gid')
        b = curve.attributes.itemByName(ATTR_GROUP, 'state')
        if not a or not b:
            return None
        return {'gid': a.value, 'sketch': curve.parentSketch.entityToken,
                'state': dict(DEFAULTS, **json.loads(b.value))}
    except Exception:
        log_exc('edit_info_of')
        return None


def _edit_sketch():
    if not _edit:
        return None
    try:
        design = adsk.fusion.Design.cast(_app.activeProduct)
        found = design.findEntityByToken(_edit['sketch'])
        for e in found or []:
            sk = adsk.fusion.Sketch.cast(e)
            if sk:
                return sk
    except Exception:
        pass
    return None


def _delete_group(sketch, gid):
    """sketch の中の、gid の付いた曲線をすべて消す。"""
    design = adsk.fusion.Design.cast(_app.activeProduct)
    token = sketch.entityToken
    seen = set()
    for a in design.findAttributes(ATTR_GROUP, 'gid'):
        try:
            ent = a.parent
            if a.value != gid or ent is None or not ent.isValid:
                continue
            if ent.parentSketch.entityToken != token:
                continue
            key = ent.entityToken
            if key in seen:
                continue
            seen.add(key)
            ent.deleteMe()
        except Exception:
            pass


def _tag(made, gid, st):
    data = json.dumps(st, ensure_ascii=False)
    for e in made:
        try:
            if e is not None and e.isValid:
                e.attributes.add(ATTR_GROUP, 'gid', gid)
                e.attributes.add(ATTR_GROUP, 'state', data)
        except Exception:
            pass


def _target_sketch():
    sk = _edit_sketch()
    if sk:
        return sk
    sk = _editing_sketch()
    if sk:
        return sk
    design = adsk.fusion.Design.cast(_app.activeProduct)
    comp = design.activeComponent
    sel = _inp.get('plane')
    plane = sel.selection(0).entity if sel and sel.selectionCount > 0 else comp.xYConstructionPlane
    sk = comp.sketches.add(plane)
    sk.name = T('sketch_name')
    return sk


# ================================================================ 設定・履歴

def _load_store():
    store = {'last': {}, 'history': [], 'favorites': [], 'lang': 'auto'}
    try:
        with open(SETTINGS_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict) and 'last' in data:
            store.update(data)
    except Exception:
        pass
    last = dict(DEFAULTS)
    last.update({k: v for k, v in store.get('last', {}).items() if k in DEFAULTS})
    store['last'] = last
    return store


def _save_store(store):
    try:
        with open(SETTINGS_PATH, 'w', encoding='utf-8') as f:
            json.dump(store, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def state_label(s):
    key = s.get('preset', 'sine')
    if key in CUSTOM_LIKE:
        m = 'param3' if key == 'curve3d' else s.get('custom_mode', 'y')
        if m == 'y':
            body = 'y=' + s.get('expr_y', '')
        elif m == 'param':
            body = 'x=' + s.get('expr_px', '') + ', y=' + s.get('expr_py', '')
        elif m == 'param3':
            body = 'x=' + s.get('expr_px', '') + ', y=' + s.get('expr_py', '') + ', z=' + s.get('expr_pz', '')
        else:
            body = 'r=' + s.get('expr_r', '')
        return (T('lbl_custom') if key == 'custom' else preset_name(key)) + ' ' + body[:40]
    if key in CURVE_PRESETS:
        return '{} {}'.format(preset_name(key), ', '.join(_curve_parts(s)))
    pm = s.get('period_mode', 'period')
    per = {'period': 'λ=' + str(s.get('period')),
           'freq': 'f=' + str(s.get('freq')),
           'cycles': T('lbl_cycles', s.get('cycles'))}[pm]
    extra = ''
    if key in ('square', 'trapezoid', 'rsquare') and str(s.get('duty')) != '50':
        extra = ' D=' + str(s.get('duty')) + '%'
    if key == 'trapezoid':
        extra += ' E=' + str(s.get('edge')) + '%'
    if key in ROUNDED_KEYS:
        extra += ' R=' + str(s.get('radius'))
    if key == 'chirp':
        per = 'λ={}→{}'.format(s.get('chirp_p0'), s.get('chirp_p1'))
    if key == 'mod':
        extra += ' {} Λ={}'.format(T('mt_' + s.get('mod_type', 'am')), s.get('mod_period'))
    if key == 'combo':
        return '{} {} L={}'.format(preset_name(key), _combo_text(s), s.get('length'))
    amp = 'H=' + str(s.get('H')) if s.get('amp_mode') == 'pp' else 'A=' + str(s.get('A'))
    return '{} {} {} L={}{}'.format(preset_name(key), amp, per, s.get('length'), extra)


def _curve_parts(s):
    """サイクロイド・インボリュートの主な設定を短い文字の並びにする (履歴・お気に入り名)。"""
    g = lambda k: _strip(s.get(k, DEFAULTS.get(k, '')))
    key = s.get('preset')
    thick = ['t=' + g('gear_thick')] if g('gear_thick') not in ('0mm', '0') else []
    if key == 'spiral':
        typ = s.get('spi_type', 'arch')
        out = [T('sp_' + typ), 'r0=' + g('spi_r0'), 'r1=' + g('spi_r1'), 'N=' + g('spi_turns')]
        if typ == 'helix':
            out.append('h=' + g('spi_height'))
            if g('sweep_d') not in ('0mm', '0'):
                out.append('φ=' + g('sweep_d'))
        return out
    if key == 'clothoid':
        return [T('cl_' + s.get('clo_mode', 'one')), 'A=' + g('clo_A'), 'L=' + g('clo_L')]
    if key == 'superellipse':
        return ['W=' + g('se_w'), 'H=' + g('se_h'), 'n=' + g('se_n')] + thick
    if key == 'indus':
        kind = s.get('ik_kind', 'cam')
        out = [T('ik_' + kind)]
        for f in INDUS_USE.get(kind, ()):
            if f in CHOICES:
                continue
            out.append('{}={}'.format(f[3:], g(f)))
        return out
    if key == 'classic':
        kind = s.get('ck_kind', 'rose')
        out = [T('ck_' + kind)]
        for f in CLASSIC_USE.get(kind, ()):
            out.append('{}={}'.format(f[3:], g(f)))
        return out
    if key == 'cycloid':
        ct = s.get('cyc_type', 'cycloid')
        out = [T('cy_' + ct)]
        if ct in ('epi', 'hypo'):
            out += ['R=' + g('cyc_R'), 'r=' + g('cyc_r'), 'd=' + g('cyc_d')]
        elif s.get('cyc_size') == 'scaled':
            out += ['H=' + g('cyc_h'), 'λ=' + g('cyc_lam')] + (['d/r=' + g('cyc_k')] if ct == 'trochoid' else [])
            out.append('n=' + g('cyc_n'))
        else:
            out += ['r=' + g('cyc_r')] + (['d=' + g('cyc_d')] if ct == 'trochoid' else []) + ['n=' + g('cyc_n')]
        return out
    if s.get('inv_mode') == 'gear':
        out = [T('im_gear'), 'm=' + g('inv_m'), 'z=' + g('inv_z'), 'α=' + g('inv_alpha')]
        if g('gear_bore') not in ('0mm', '0'):
            out.append('φ=' + g('gear_bore'))
        if g('gear_thick') not in ('0mm', '0'):
            out.append('t=' + g('gear_thick'))
        return out
    return [T('im_curve'), 'rb=' + g('inv_rb'), 'r=' + g('inv_rend')]


def add_history(store, state):
    hist = [h for h in store['history'] if h.get('state') != state]
    hist.insert(0, {'time': time.strftime('%m/%d %H:%M'), 'state': state})
    store['history'] = hist[:HISTORY_MAX]


# ================================================================ ダイアログの値の読み書き

def _selected_index(w):
    for i in range(w.listItems.count):
        if w.listItems.item(i).isSelected:
            return i
    return 0


def read_state():
    """入力欄の内容 (式の文字列のまま) を辞書にする。履歴保存用。"""
    s = {}
    for k in DEFAULTS:
        w = _inp.get(k)
        if k == 'preset' and 'pb_sine' in _inp:
            s[k] = _preset_key
        elif w is None:
            s[k] = DEFAULTS[k]
        elif k in CHOICES:
            keys = CHOICES[k][0]
            s[k] = keys[min(_selected_index(w), len(keys) - 1)]
        elif isinstance(w, adsk.core.ValueCommandInput):
            s[k] = w.expression
        else:
            s[k] = w.value
    return s


def sync_amp():
    """振幅 A と全体の幅 H を、いま使っている方から計算してそろえる。
    (サイン波なら H = 2A、整流波形なら H = A、減衰サイン波は描く範囲の実際の幅)"""
    global _loading
    try:
        st = read_state()
        if st['preset'] in CUSTOM_LIKE:
            return
        v = read_numbers(st)
        lam = resolve_period(v)
        span = wave_span(v, lam)
        if span <= 1e-12:
            return
        if st['amp_mode'] == 'pp':
            target, val = 'A', v['H'] / span
        else:
            target, val = 'H', abs(v['A']) * span
        w = _inp[target]
        new = '{:.6g} mm'.format(val)
        if w.expression != new:
            old = _loading
            _loading = True
            try:
                w.expression = new
            finally:
                _loading = old
    except Exception:
        pass   # 入力途中などで計算できないときは何もしない


def _set_expr(k, new):
    global _loading
    w = _inp.get(k)
    if w is None or w.expression == new:
        return
    old = _loading
    _loading = True
    try:
        w.expression = new
    finally:
        _loading = old


def _fit_carrier():
    """変調波を選んだとき、搬送波 (共通の「周期」) が変調の周期に比べて粗すぎれば細かくする
    (変調の周期の 1/8。うねりが見えるように)。"""
    try:
        st = read_state()
        v = read_numbers(st)
        lam, Pm = resolve_period(v), v['mod_period']
        if Pm > 0 and lam > Pm / 4.0:
            global _carrier_saved
            new = '{:.4g} mm'.format(Pm / 8.0)
            # 元の指定 (方法と各欄の式) を覚えておき、ほかの波形に戻ったら元に戻す
            _carrier_saved = dict(mode=st['period_mode'], new=new,
                                  exprs={k: _inp[k].expression for k in ('period', 'freq', 'cycles') if k in _inp})
            if st['period_mode'] != 'period':
                _select_key(_inp['period_mode'], PERIOD_KEYS, 'period')
            _set_expr('period', new)
            sync_period()
            log('mod: carrier period {} -> {}'.format(lam, Pm / 8.0))
    except Exception:
        log_exc('fit carrier')


_carrier_saved = None   # 変調波で搬送波の周期を細かくする前の指定 (戻すため)


def _restore_carrier():
    """変調波からほかの波形に移ったとき、自動で細かくした周期を元に戻す。
    変調波を選んでいる間に周期を手で変えていたら、その値を優先して戻さない。"""
    global _carrier_saved
    sv, _carrier_saved = _carrier_saved, None
    if not sv:
        return
    try:
        if _inp['period'].expression != sv['new'] or read_state()['period_mode'] != 'period':
            log('mod: carrier left as edited')
            return
        for k, e in sv['exprs'].items():
            _set_expr(k, e)
        if sv['mode'] != 'period':
            _select_key(_inp['period_mode'], PERIOD_KEYS, sv['mode'])
        log('mod: carrier period restored ({})'.format(sv['exprs'].get('period')))
    except Exception:
        log_exc('restore carrier')


def _apply_sample3d():
    """3D のサンプル式を選んだら、式・t の範囲・点数・閉じるかを入れる (選んだ名前はそのまま表示)。"""
    global _loading
    try:
        key = SAMPLE3D_KEYS[_selected_index(_inp['s3d_sample'])]
        if key == 'pick':
            return
        px, py, pz, t0, t1, n, closed = SAMPLE3D[key]
        if (_inp['expr_px'].value, _inp['expr_py'].value, _inp['expr_pz'].value) == (px, py, pz):
            return                         # 同じサンプルを入れ直さない (同じ通知が 2 回来ることがある)
        old = _loading
        _loading = True
        try:
            for k, e in (('expr_px', px), ('expr_py', py), ('expr_pz', pz), ('t_start', t0), ('t_end', t1)):
                _inp[k].value = e          # 文字の欄
            _inp['count'].value = n
            _inp['closed'].value = closed
        finally:
            _loading = old
        log('sample3d: ' + key)
    except Exception:
        log_exc('sample3d')


def sample3d_of(px, py, pz):
    """今の式がどのサンプル式と同じか (同じものがなければ None)。"""
    for k, v in SAMPLE3D.items():
        if (px.strip(), py.strip(), pz.strip()) == v[:3]:
            return k
    return None


def update_s3d_desc():
    """サンプル式の説明 (今の式がサンプルのままなら、その式の説明と変えると形が変わる数)。"""
    w = _inp.get('s3d_desc')
    if w is None:
        return
    try:
        key = sample3d_of(_inp['expr_px'].value, _inp['expr_py'].value, _inp['expr_pz'].value)
    except Exception:
        key = None
    if key:
        text = '<b>{}</b><br>{}'.format(T('s3_' + key), T('s3d_desc_' + key))
    else:
        text = '<span style="color:#888">{}</span>'.format(T('s3d_desc_none'))
    _set_text('s3d_desc', text)


_last_swap = (None, 0.0)


def swap_exprs3d(bid):
    """3D の式 x(t), y(t), z(t) を入れ替える (ボタン)。"""
    global _loading, _last_swap
    now = time.time()
    if _last_swap[0] == bid and now - _last_swap[1] < 0.4:
        return                              # 1 回押しても通知が 2 回来ることがある (2 回入れ替えると元に戻ってしまう)
    _last_swap = (bid, now)
    order = dict((b, o) for b, _, o in SWAP3D)[bid]
    old = [_inp[k].value for k in ('expr_px', 'expr_py', 'expr_pz')]
    new = [old[i] for i in order]
    prev = _loading
    _loading = True
    try:
        for k, e in zip(('expr_px', 'expr_py', 'expr_pz'), new):
            _inp[k].value = e
    finally:
        _loading = prev
    update_s3d_desc()
    log('swap3d: ' + bid)


def rot3d_angles():
    """3D 回転の角度 (rad) の組。欄がないときは 0。"""
    out = []
    for k in ROT3D_KEYS:
        try:
            out.append(_val(k) if k in _inp else 0.0)
        except ValueError:
            raise
        except Exception:
            out.append(0.0)
    return tuple(out)


def rotate3d(q, ax, ay, az):
    """点 (x, y, z) を X 軸 → Y 軸 → Z 軸のまわりの順に回す (式の原点が中心)。"""
    x, y, z = q[0], q[1], (q[2] if len(q) > 2 else 0.0)
    if ax:
        c, s_ = math.cos(ax), math.sin(ax)
        y, z = y * c - z * s_, y * s_ + z * c
    if ay:
        c, s_ = math.cos(ay), math.sin(ay)
        x, z = x * c + z * s_, -x * s_ + z * c
    if az:
        c, s_ = math.cos(az), math.sin(az)
        x, y = x * c - y * s_, x * s_ + y * c
    return x, y, z


def rot3d_step():
    """ステップボタンで 1 回に回す角度 (度、整数)。"""
    return _clamp(_store.get('rot3_step'), ROT3D_STEP_MIN, ROT3D_STEP_MAX, ROT3D_STEP_DEF)


def update_rot3d_btn_texts():
    st_ = rot3d_step()
    for bid, (_k, sgn) in ROT3D_BTNS.items():
        w = _inp.get(bid)
        if w is not None:
            _set_if(w, 'text', '{}{}\u00b0'.format('\u2212' if sgn < 0 else '+', st_))


_last_step = (None, 0.0)


def step_rot3d(bid):
    """3D 回転の角度を、ステップの角度だけ増やす / 減らす (ボタン)。-180° より大きく 180° 以下にまとめる。"""
    global _loading, _last_step
    now = time.time()
    if _last_step[0] == bid and now - _last_step[1] < 0.4:
        return                              # 1 回押しても通知が 2 回来ることがある
    _last_step = (bid, now)
    k, sgn = ROT3D_BTNS[bid]
    w = _inp[k]
    try:
        cur = math.degrees(w.value) if w.isValidExpression else 0.0
    except Exception:
        cur = 0.0
    a = cur + sgn * rot3d_step()
    a = (a + 180.0) % 360.0 - 180.0
    if abs(a + 180.0) < 1e-9:
        a = 180.0
    a = round(a, 6)
    prev = _loading
    _loading = True
    try:
        w.expression = '{:g} deg'.format(a)
    finally:
        _loading = prev
    log('rot3d step: {} -> {:g}'.format(bid, a))


def sync_period():
    """周期・周波数・波の数を、いま使っている指定方法から計算してそろえる。"""
    try:
        st = read_state()
        if st['preset'] in CUSTOM_LIKE:
            return
        v = read_numbers(st)
        lam = resolve_period(v)
        m = st['period_mode']
        if m != 'period':
            _set_expr('period', '{:.10g} mm'.format(lam))
        if m != 'freq':
            _set_expr('freq', '{:.10g}'.format(1.0 / lam))
        if m != 'cycles':
            _set_expr('cycles', '{:.10g}'.format(v['length'] / lam))
    except Exception:
        pass


def sync_phase():
    """位相の度・ラジアン・周期の割合を、いま使っている単位からそろえる。"""
    try:
        st = read_state()
        if st['preset'] in CUSTOM_LIKE:
            return
        rad = read_numbers(st)['phase']
        u = st['phase_unit']
        if u != 'deg':
            _set_expr('phase', '{:.10g} deg'.format(math.degrees(rad)))
        if u != 'rad':
            _set_expr('phase_rad', '{:.10g} rad'.format(rad))
        if u != 'frac':
            _set_expr('phase_frac', '{:.10g}'.format(round(rad / TWO_PI, 12)))
    except Exception:
        pass


def sync_all():
    sync_amp()
    sync_period()
    sync_phase()


def _set_preset(key):
    """波形ボタンを 1 つだけ押された状態にする。"""
    global _preset_key, _loading
    if key not in PRESET_KEYS:
        return
    _preset_key = key
    old = _loading
    _loading = True
    try:
        for k in PRESET_KEYS:
            b = _inp.get('pb_' + k)
            if b is not None and b.value != (k == key):
                b.value = (k == key)
    finally:
        _loading = old


def write_state(s):
    global _loading
    _loading = True
    try:
        for k, val in s.items():
            if k == 'preset' and 'pb_sine' in _inp:
                _set_preset(val)
                continue
            w = _inp.get(k)
            if w is None:
                continue
            if k in CHOICES:
                keys = CHOICES[k][0]
                if val in keys:
                    w.listItems.item(keys.index(val)).isSelected = True
            elif isinstance(w, adsk.core.ValueCommandInput):
                w.expression = str(val)
            elif isinstance(w, adsk.core.IntegerSpinnerCommandInput):
                w.value = int(val)
            elif isinstance(w, adsk.core.BoolValueCommandInput):
                w.value = bool(val)
            else:
                w.value = str(val)
    finally:
        _loading = False
    update_visibility()


def _val(k, scale=1.0):
    w = _inp[k]
    if not w.isValidExpression:
        raise ValueError(T('err_value', w.name))
    return w.value * scale


def read_numbers(state):
    """プリセット計算用の数値 (mm / rad / 0〜1)。"""
    mm = 10.0
    return {
        'preset': state['preset'],
        'amp_mode': state['amp_mode'],
        'A': _val('A', mm),
        'H': _val('H', mm),
        'period_mode': state['period_mode'],
        'period': _val('period', mm),
        'freq': _val('freq'),
        'cycles': _val('cycles'),
        'phase': {'deg': lambda: _val('phase'), 'rad': lambda: _val('phase_rad'),
                  'frac': lambda: _val('phase_frac') * TWO_PI}[state.get('phase_unit', 'deg')](),
        'offset': _val('offset', mm),
        'duty': _val('duty') / 100.0,
        'edge': _val('edge') / 100.0 if 'edge' in _inp else 0.1,
        'radius': _val('radius', mm) if 'radius' in _inp else 0.0,
        'decay': _val('decay', mm),
        'x0': _val('x0', mm),
        'length': _val('length', mm),
        'ppp': _inp['ppp'].value,
        'cyc_type': state.get('cyc_type', 'cycloid'),
        'cyc_size': state.get('cyc_size', 'radius'),
        'cyc_r': _opt('cyc_r', mm),
        'cyc_d': _opt('cyc_d', mm),
        'cyc_R': _opt('cyc_R', mm),
        'cyc_k': _opt('cyc_k'),
        'cyc_h': _opt('cyc_h', mm),
        'cyc_lam': _opt('cyc_lam', mm),
        'cyc_n': _inp['cyc_n'].value if 'cyc_n' in _inp else DEFAULTS['cyc_n'],
        'inv_mode': state.get('inv_mode', 'curve'),
        'inv_rb': _opt('inv_rb', mm),
        'inv_rend': _opt('inv_rend', mm),
        'inv_base': bool(state.get('inv_base')),
        'inv_m': _opt('inv_m', mm),
        'inv_z': _inp['inv_z'].value if 'inv_z' in _inp else DEFAULTS['inv_z'],
        'inv_alpha': _opt('inv_alpha'),
        'gear_pitch': bool(state.get('gear_pitch')),
        'gear_circles': bool(state.get('gear_circles')),
        'gear_center': bool(state.get('gear_center')),
        'gear_bore': _opt('gear_bore', mm),
        'gear_thick': _opt('gear_thick', mm),
        'gear_dir': state.get('gear_dir', 'one'),
        'gear_flip': bool(state.get('gear_flip')),
        'chirp_p0': _opt('chirp_p0', mm),
        'chirp_p1': _opt('chirp_p1', mm),
        'chirp_mode': state.get('chirp_mode', 'lin'),
        'mod_type': state.get('mod_type', 'am'),
        'mod_period': _opt('mod_period', mm),
        'mod_depth': _opt('mod_depth') / 100.0,
        'mod_index': _opt('mod_index'),
        'spi_type': state.get('spi_type', 'arch'),
        'spi_r0': _opt('spi_r0', mm),
        'spi_r1': _opt('spi_r1', mm),
        'spi_turns': _opt('spi_turns'),
        'spi_height': _opt('spi_height', mm),
        'sweep_d': _opt('sweep_d', mm),
        'clo_A': _opt('clo_A', mm),
        'clo_L': _opt('clo_L', mm),
        'clo_mode': state.get('clo_mode', 'one'),
        'se_w': _opt('se_w', mm),
        'se_h': _opt('se_h', mm),
        'se_n': _opt('se_n'),
        'combo_op': state.get('combo_op', 'sum'),
        'ck_kind': state.get('ck_kind', 'rose'),
        'ik_kind': state.get('ik_kind', 'cam'), 'ik_law': state.get('ik_law', 'cycloid'),
        'ik_pat': state.get('ik_pat', 'rdr'), 'ik_thr': state.get('ik_thr', 'metric'),
        'ik_side': state.get('ik_side', 'ext'),
        'ik_h': _opt('ik_h', mm), 'ik_L': _opt('ik_L', mm), 'ik_rise': _opt('ik_rise'), 'ik_dwell': _opt('ik_dwell'),
        'ik_count': _opt('ik_count'), 'ik_m': _opt('ik_m', mm), 'ik_z': _opt('ik_z'), 'ik_pa': _opt('ik_pa'),
        'ik_p': _opt('ik_p', mm), 'ik_n': _opt('ik_n'), 'ik_t': _opt('ik_t', mm),
        'ck_a': _opt('ck_a', mm), 'ck_b': _opt('ck_b', mm), 'ck_n': _opt('ck_n'), 'ck_d': _opt('ck_d'),
        'ck_ph': _opt('ck_ph'), 'ck_count': _opt('ck_count'),
        'combo_use3': bool(state.get('combo_use3')),
        **_combo_numbers(state),
    }


def _combo_numbers(state):
    mm = 10.0
    out = {}
    for j in range(1, COMBO_N + 1):
        out['combo_w%d' % j] = state.get('combo_w%d' % j, 'sine')
        out['combo_a%d' % j] = _opt('combo_a%d' % j, mm)
        out['combo_p%d' % j] = _opt('combo_p%d' % j, mm)
        out['combo_ph%d' % j] = _opt('combo_ph%d' % j)
    return out


def _opt(k, scale=1.0):
    """欄があれば読み、なければ 0 (その欄を使わない波形のとき)。"""
    if k not in _inp:
        return 0.0
    return _val(k, scale)


def build_geometry():
    """現在の入力から (runs, 閉じたカスタム曲線, 底辺y, 設定, 説明文) を作る。"""
    st = read_state()
    base_y = _val('base_y', 10.0) if st['close_base'] else None
    if st['preset'] in CUSTOM_LIKE:
        if st['preset'] == 'curve3d':
            st = dict(st, custom_mode='param3')
        segs = compute_custom(st)
        n = sum(len(s) for s in segs)
        closed = st['closed'] and st['custom_mode'] != 'y' and len(segs) == 1
        is3d = st['custom_mode'] == 'param3'
        info = T('info_points', n) + (T('info_split', len(segs)) if len(segs) > 1 else '')
        if is3d:
            ang = rot3d_angles()
            if any(abs(a) > 1e-12 for a in ang):
                segs = [[rotate3d(q, *ang) for q in s_] for s_ in segs]
                info += '<br>' + T('info_rot3d', *['{:.6g}'.format(math.degrees(a)) for a in ang])
            info += '<br>' + T('info_3d')
            base_y = None                          # 3D の曲線は底辺で閉じない

        def _shift(q, dx, dy):
            return (q[0] + dx, q[1] + dy) + tuple(q[2:])
        if closed:
            seg = segs[0]
            if st.get('align') == 'center':
                dx = -(min(p[0] for p in seg) + max(p[0] for p in seg)) / 2.0
                dy = -(min(p[1] for p in seg) + max(p[1] for p in seg)) / 2.0
                seg = [_shift(q, dx, dy) for q in seg]
            return None, seg, None, st, info
        kind = ('curve3' if is3d else 'curve') if st['curve_type'] == 'spline' else 'line'
        runs = []
        for seg in segs:
            if kind == 'curve':
                runs.extend(('curve', c) for c in chunk_points(seg))
            else:
                runs.append(('line', seg))
        if base_y is not None and len(segs) > 1:
            base_y = None
            info += T('info_nobase')
        if st.get('align') == 'center':
            # 曲線全体の中央を基準点に合わせる (高さ z はそのまま)
            pts = [p for s_ in segs for p in s_]
            dx = -(min(p[0] for p in pts) + max(p[0] for p in pts)) / 2.0
            dy = -(min(p[1] for p in pts) + max(p[1] for p in pts)) / 2.0
            runs = [(k, [_shift(q, dx, dy) for q in p]) for k, p in runs]
            if base_y is not None:
                base_y += dy
        return runs, None, base_y, st, info
    v = read_numbers(st)
    if st['preset'] in CURVE_PRESETS:
        if st['preset'] == 'indus':
            runs, info = compute_indus(v)
            n = sum(len(p_) for _, p_ in runs)
            return runs, None, None, st, '<b>{}</b><br>{}'.format(indus_summary(info), T('info_points', n))
        if st['preset'] == 'classic':
            runs, seg, info = compute_classic(v)
            n = len(seg) if seg else sum(len(p_) for _, p_ in runs)
            text = '<b>{}</b><br>{}'.format(classic_summary(info), T('info_points', n))
            if seg is not None:
                return None, seg, None, st, text
            return runs, None, None, st, text
        runs, closed, info = CURVE_FUNCS[st['preset']](v)
        if closed or st['preset'] != 'cycloid':
            base_y = None                          # 閉じた形・インボリュートは底辺で閉じない (欄も隠している)
        elif st.get('align') == 'center' and st['preset'] == 'cycloid':
            xs = [x for k_, p_ in runs for x, _ in p_]
            dx = -(min(xs) + max(xs)) / 2.0
            runs = [(k_, [(x + dx, y) for x, y in p_]) for k_, p_ in runs]
        n = sum(len(p_) for _, p_ in runs)
        return runs, None, base_y, st, '<b>{}</b><br>{}'.format(curve_summary(v, info), T('info_points', n))
    runs = compute_preset(v)
    if st.get('align') == 'center':
        dx = -v['length'] / 2.0          # 波の長さの中央を基準点に合わせる
        runs = [(k, [(x + dx, y) for x, y in p]) for k, p in runs]
    f, per = combo_summary(v, runs) if st['preset'] == 'combo' else preset_summary(v)
    n = sum(len(p) for _, p in runs)
    return runs, None, base_y, st, '<b>{}</b><br>{}<br>{}'.format(f, per, T('info_points', n))


# ================================================================ 表示の切り替え

_layout_dirty = True   # 欄の表示・開閉が変わり、ダイアログの大きさを合わせ直す必要があるか


def _show(w, on):
    """表示・非表示を、変わるときだけ切り替える (同じ値を書くだけでも Fusion がダイアログを組み直し、
    スクロールが一番上に戻ってしまうため)。"""
    global _layout_dirty
    if w is None:
        return
    on = bool(on)
    try:
        if w.isVisible != on:
            w.isVisible = on
            _layout_dirty = True
    except Exception:
        pass


def _set_if(w, attr, val):
    """値が変わるときだけ書く。"""
    if w is None:
        return
    try:
        if getattr(w, attr) != val:
            setattr(w, attr, val)
    except Exception:
        pass

def update_visibility():
    st = read_state()
    is_custom = st['preset'] in CUSTOM_LIKE
    pm = st['period_mode']
    cm = 'param3' if st['preset'] == 'curve3d' else st['custom_mode']

    key = st['preset']
    is_wave = not is_custom and key not in CURVE_PRESETS
    _show(_inp['grp_wave'], is_wave)
    for g, on in (('grp_cyc', key == 'cycloid'), ('grp_inv', key == 'involute')):
        _show(_inp.get(g), on)
    ct, cs, im = st.get('cyc_type'), st.get('cyc_size'), st.get('inv_mode')
    flower = ct in ('epi', 'hypo')
    scaled = cs == 'scaled' and not flower
    for k, on in (('cyc_size', not flower),
                  ('cyc_r', flower or not scaled),
                  ('cyc_d', ct != 'cycloid' and (flower or not scaled)),
                  ('cyc_R', flower),
                  ('cyc_k', ct == 'trochoid' and scaled),
                  ('cyc_h', scaled), ('cyc_lam', scaled),
                  ('cyc_n', not flower),
                  ('inv_rb', im == 'curve'), ('inv_rend', im == 'curve'), ('inv_base', im == 'curve'),
                  ('inv_m', im == 'gear'), ('inv_z', im == 'gear'), ('inv_alpha', im == 'gear')):
        _show(_inp.get(k), on)
    gear = key == 'involute' and im == 'gear'
    _show(_inp.get('grp_gear_aux'), gear)
    _show(_inp.get('grp_gear_ext'), _is_closed_shape(st))
    for g, on in (('grp_chirp', key == 'chirp'), ('grp_mod', key == 'mod'), ('grp_spi', key == 'spiral'),
                  ('grp_clo', key == 'clothoid'), ('grp_se', key == 'superellipse'), ('grp_ck', key == 'classic'), ('grp_ik', key == 'indus')):
        _show(_inp.get(g), on)
    ik = st.get('ik_kind', 'cam')
    for f in INDUS_FIELDS:
        on = f in INDUS_USE.get(ik, ())
        if f == 'ik_dwell' and st.get('ik_pat', 'rdr') != 'rdr':
            on = False
        if f == 'ik_rise' and st.get('ik_pat', 'rdr') != 'rdr':
            on = False
        _show(_inp.get(f), on)
    if key == 'indus':
        update_ik_desc(st)
    ck = st.get('ck_kind', 'rose')
    for f in CLASSIC_FIELDS:
        _show(_inp.get(f), f in CLASSIC_USE.get(ck, ()))
    if key == 'classic':
        update_ck_desc(ck)
    mt, spt = st.get('mod_type', 'am'), st.get('spi_type', 'arch')
    _show(_inp.get('mod_depth'), mt == 'am')
    _show(_inp.get('mod_index'), mt == 'fm')
    _set_if(_inp.get('spi_height'), 'isEnabled', spt == 'helix')   # 隠さずに無効にする (高さが変わらないように)
    _show(_inp.get('grp_sweep'), _is_sweepable(st))
    # チャープは共通の「周期」を使わない (開始・終了の周期を使う)
    for k in ('period_mode', 'period', 'freq', 'cycles'):
        _set_if(_inp.get(k), 'isEnabled', key not in ('chirp', 'combo'))
    # 合成波は成分ごとに振幅・周期・位相を持つので、共通の欄は使わない (隠さずに無効にする)
    for k in ('amp_mode', 'A', 'H', 'phase_unit', 'phase', 'phase_rad', 'phase_frac'):
        _set_if(_inp.get(k), 'isEnabled', key != 'combo')
    for j in range(1, COMBO_N + 1):
        _show(_inp.get('grp_cmp%d' % j), key == 'combo')
    _show(_inp.get('grp_combo'), key == 'combo')
    prod = st.get('combo_op', 'sum') == 'prod'
    use3 = bool(st.get('combo_use3'))
    for j in range(1, COMBO_N + 1):
        on = j != 3 or use3
        for f in ('w', 'p', 'ph'):
            _set_if(_inp.get('combo_%s%d' % (f, j)), 'isEnabled', on)
        _set_if(_inp.get('combo_a%d' % j), 'isEnabled', on and (j == 1 or not prod))   # 掛け算は成分 1 の振幅だけ
    in_sketch = _in_sketch_edit()
    for k in ('gear_thick', 'gear_dir'):
        _set_if(_inp.get(k), 'isEnabled', not in_sketch)
    _set_if(_inp.get('gear_flip'), 'isEnabled', not in_sketch and st.get('gear_dir') != 'sym')
    _show(_inp.get('gear_ext_note'), in_sketch)
    _set_if(_inp.get('sweep_d'), 'isEnabled', not in_sketch)
    _show(_inp.get('sweep_note'), in_sketch)
    # 底辺で閉じるのは、端のある波形だけ
    _show(_inp.get('grp_out'), not (key in ('involute', 'spiral', 'clothoid', 'superellipse', 'classic', 'indus') or (key == 'cycloid' and flower)
                                    or (key in CUSTOM_LIKE and cm == 'param3')))
    _show(_inp['grp_custom'], is_custom)
    _show(_inp['A'], st['amp_mode'] == 'center')
    _show(_inp['H'], st['amp_mode'] == 'pp')
    pu = st.get('phase_unit', 'deg')
    _show(_inp['phase'], pu == 'deg')
    _show(_inp['phase_rad'], pu == 'rad')
    _show(_inp['phase_frac'], pu == 'frac')
    _show(_inp['period'], pm == 'period')
    _show(_inp['freq'], pm == 'freq')
    _show(_inp['cycles'], pm == 'cycles')
    key = st['preset']
    _show(_inp['duty'], key in ('square', 'trapezoid', 'rsquare'))
    for k, on in (('edge', key == 'trapezoid'), ('radius', key in ROUNDED_KEYS)):
        if k in _inp:
            _show(_inp[k], on)
    _show(_inp['decay'], key == 'damped')
    _show(_inp['ppp'], not is_custom and key not in LINE_KEYS)

    for k, on in {'expr_y': cm == 'y', 'x_start': cm == 'y', 'x_end': cm == 'y',
                  'expr_px': cm in ('param', 'param3'), 'expr_py': cm in ('param', 'param3'),
                  'expr_pz': cm == 'param3',
                  'expr_r': cm == 'polar', 't_start': cm != 'y', 't_end': cm != 'y',
                  'closed': cm != 'y'}.items():
        _show(_inp[k], on)
    # 3D 曲線ボタンのときは形式を選ばせない (3D に固定)。サンプル式は 3D のときだけ
    _show(_inp.get('custom_mode'), st['preset'] == 'custom')
    _show(_inp.get('back_params'), st['preset'] == 'custom')
    _show(_inp.get('s3d_sample'), cm == 'param3')
    _show(_inp.get('s3d_desc'), cm == 'param3')
    _show(_inp.get('swap_table'), cm == 'param3')
    _show(_inp.get('grp_rot3d'), is_custom and cm == 'param3')   # 3D の式のときだけ (前回の形式が 3D でも、ほかの波形では出さない)
    if cm == 'param3':
        update_s3d_desc()
    _show(_inp['base_y'], st['close_base'])
    _show(_inp['to_formula'], not is_custom)
    _set_if(_inp['to_formula'], 'isEnabled', st['preset'] not in ROUNDED_KEYS)   # 円弧を含む波形は式にできない
    for b, on in (('cyc_formula', True), ('inv_formula', im == 'curve'), ('spi_formula', True)):
        _set_if(_inp.get(b), 'isEnabled', on)
    update_wave_help(st['preset'])
    update_edit_ui()


def update_wave_help(key):
    """選んでいる波形の名前と説明、各寸法の説明を波形に合わせて切り替える。"""
    name, desc = preset_name(key), T('wd_' + key)
    w = _inp.get('wave_desc')
    if w is not None:
        _set_if(w, 'formattedText', '<b>{}</b><br>{}'.format(name, desc))
    a = _inp.get('A') if tips_on() else None
    if a is not None:
        _set_if(a, 'tooltipDescription', T({'fullrect': 'tt_A_rect', 'halfrect': 'tt_A_rect',
                                            'damped': 'tt_A_damped'}.get(key, 'tt_A')))
    p = _inp.get('period') if tips_on() else None
    if p is not None:
        _set_if(p, 'tooltipDescription', T('tt_period_full' if key == 'fullrect' else 'tt_period'))


def tips_on():
    """マウスを重ねたときの説明 (ポップアップ) を出すか。設定タブで切り替え、次にダイアログを開いたときから反映。"""
    return bool(_store.get('show_tips', True))


def strip_tooltips(inputs, _seen=None):
    """ダイアログのすべての欄の説明を消す (ポップアップを出さない設定のとき)。
    グループの中 (children) と、表の中 (getInputAtPosition) もたどる。同じ欄は 2 回たどらない。"""
    if _seen is None:
        _seen = set()
    for i in range(inputs.count):
        w = inputs.item(i)
        try:
            wid = w.id
        except Exception:
            continue
        if wid in _seen:
            continue
        _seen.add(wid)
        if wid != 'show_tips':              # 切り替えの欄そのものの説明は残す
            for attr in ('tooltipDescription', 'tooltip'):
                try:
                    setattr(w, attr, '')
                except Exception:
                    pass
        g = adsk.core.GroupCommandInput.cast(w)
        if g:
            strip_tooltips(g.children, _seen)
            continue
        t = adsk.core.TableCommandInput.cast(w)
        if t:
            for r in range(t.rowCount):
                for c in range(12):
                    try:
                        cw = t.getInputAtPosition(r, c)
                    except Exception:
                        cw = None
                    if cw and cw.id not in _seen:
                        _seen.add(cw.id)
                        for attr in ('tooltipDescription', 'tooltip'):
                            try:
                                setattr(cw, attr, '')
                            except Exception:
                                pass


def update_edit_ui():
    info = _inp.get('edit_info')
    if info is None:
        return
    banner = _inp.get('edit_banner')
    if _edit:
        text = '<b>{}</b>'.format(T('edit_info', state_label(_edit['state'])))
        _set_if(info, 'formattedText', text)
        if banner is not None:
            _set_if(banner, 'formattedText', text)
            _show(banner, True)
    else:
        _set_if(info, 'formattedText', T('edit_none'))
        if banner is not None:
            _set_if(banner, 'formattedText', '')
            _show(banner, False)
    _show(_inp['edit_cancel'], bool(_edit))
    if 'plane' in _inp:
        _show(_inp['plane'], not _edit)


def _clear_selection(sel):
    global _loading
    _loading = True
    try:
        sel.clearSelection()
    except Exception:
        pass
    finally:
        _loading = False


def _select_first(dd):
    global _loading
    old = _loading
    _loading = True
    try:
        if dd.listItems.count and not dd.listItems.item(0).isSelected:
            dd.listItems.item(0).isSelected = True
    finally:
        _loading = old


LIST_ITEM_MAX = 20   # 履歴・お気に入りの一覧に出す文字数の上限。長い項目があるとドロップダウンが広がり、左の項目名が切れるため


def _short_item(text):
    """一覧の項目を LIST_ITEM_MAX 文字までに縮める (超えた分は … にする)。"""
    text = str(text)
    return text if len(text) <= LIST_ITEM_MAX else text[:LIST_ITEM_MAX - 1] + '…'


def _history_item(e):
    """履歴の一覧の項目: 中身を先頭に、日付 (MM/DD) を後ろに付ける。全体で LIST_ITEM_MAX 文字まで。"""
    date = str(e.get('time', ''))[:5]
    body = str(state_label(e.get('state', {})))
    room = LIST_ITEM_MAX - len(date) - 1
    if len(body) > room:
        body = body[:room - 1].rstrip(' ,') + '…'
    return '{} {}'.format(body, date) if date else body


def refresh_lists(store, fav_sel=None):
    """履歴とお気に入りの一覧を作り直す。fav_sel: 選んだ状態にするお気に入りの名前。"""
    global _loading
    _loading = True
    try:
        h = _inp['history']
        h.listItems.clear()
        h.listItems.add(T('list_pick') if store['history'] else T('list_empty'), True)
        for e in store['history']:
            h.listItems.add(_history_item(e), False)
        f = _inp['favorites']
        f.listItems.clear()
        f.listItems.add(T('list_pick') if store['favorites'] else T('list_empty'), fav_sel is None)
        for e in store['favorites']:
            f.listItems.add(_short_item('★ ' + e['name']), e['name'] == fav_sel)
    finally:
        _loading = False


def _strip(expr):
    return str(expr).replace(' ', '')


def _combo_text(s):
    """合成波の成分を短い文字にする (例: 10/40+4/10)。"""
    out = []
    for j in range(1, COMBO_N + 1):
        if j == 3 and not s.get('combo_use3'):
            continue
        out.append('{}/{}'.format(_strip(str(s.get('combo_a%d' % j, ''))), _strip(str(s.get('combo_p%d' % j, '')))))
    return ('×' if s.get('combo_op', 'sum') == 'prod' else '+').join(out)


def default_fav_name(st):
    """お気に入り名の初期値: 作成日と主な設定値をコンマで区切ったもの。"""
    parts = [time.strftime('%Y-%m-%d'), preset_name(st['preset'])]
    if st['preset'] in CUSTOM_LIKE:
        m = 'param3' if st['preset'] == 'curve3d' else st.get('custom_mode', 'y')
        if m == 'y':
            parts.append('y=' + _strip(st['expr_y']))
            parts.append('x={}~{}'.format(_strip(st['x_start']), _strip(st['x_end'])))
        elif m in ('param', 'param3'):
            parts.append('x=' + _strip(st['expr_px']))
            parts.append('y=' + _strip(st['expr_py']))
            if m == 'param3':
                parts.append('z=' + _strip(st.get('expr_pz', '')))
            parts.append('t={}~{}'.format(_strip(st['t_start']), _strip(st['t_end'])))
        else:
            parts.append('r=' + _strip(st['expr_r']))
            parts.append('t={}~{}'.format(_strip(st['t_start']), _strip(st['t_end'])))
        return ', '.join(parts)
    if st['preset'] in CURVE_PRESETS:
        return ', '.join(parts + _curve_parts(st))
    if st['preset'] == 'combo':
        return ', '.join(parts + [_combo_text(st), 'L=' + _strip(st['length'])])
    parts.append('H=' + _strip(st['H']) if st['amp_mode'] == 'pp' else 'A=' + _strip(st['A']))
    if st['preset'] == 'chirp':
        parts.append('λ={}~{}'.format(_strip(st['chirp_p0']), _strip(st['chirp_p1'])))
        parts.append(T('chm_' + st.get('chirp_mode', 'lin')))
    else:
        parts.append({'period': 'λ=' + _strip(st['period']),
                      'freq': 'f=' + _strip(st['freq']) + '/mm',
                      'cycles': 'n=' + _strip(st['cycles'])}[st['period_mode']])
    if st['preset'] == 'mod':
        parts.append(T('mt_' + st.get('mod_type', 'am')))
        parts.append('Λ=' + _strip(st['mod_period']))
        parts.append(('m=' + _strip(st['mod_depth']) + '%') if st.get('mod_type', 'am') == 'am' else 'β=' + _strip(st['mod_index']))
    parts.append('L=' + _strip(st['length']))
    if st['preset'] in ('square', 'trapezoid', 'rsquare'):
        parts.append('D=' + _strip(st['duty']) + '%')
    if st['preset'] == 'trapezoid':
        parts.append('E=' + _strip(st['edge']) + '%')
    if st['preset'] in ROUNDED_KEYS:
        parts.append('R=' + _strip(st['radius']))
    if st['preset'] == 'damped':
        parts.append('τ=' + _strip(st['decay']))
    for k, label in (('phase', 'φ'), ('offset', 'y0'), ('x0', 'x0')):
        v = _strip(st[k])
        if v not in ('0mm', '0deg', '0'):
            parts.append('{}={}'.format(label, v))
    if st.get('close_base'):
        parts.append('base=' + _strip(st['base_y']))
    return ', '.join(parts)


def update_fav_name():
    """お気に入り名が自動の名前のままなら、今の設定で作り直す。"""
    global _loading
    w = _inp.get('fav_name')
    if w is None or not _fav_auto:
        return
    try:
        name = default_fav_name(read_state())
    except Exception:
        return
    if w.value != name:
        old = _loading
        _loading = True
        try:
            w.value = name
        finally:
            _loading = old


# ================================================================ プレビュー判定

def _snapshot():
    st = read_state()
    sel = _inp.get('plane')
    try:
        st['_plane'] = sel.selection(0).entity.entityToken if sel and sel.selectionCount > 0 else ''
    except Exception:
        st['_plane'] = str(sel.selectionCount) if sel else ''
    st['_edit'] = _edit['gid'] if _edit else ''
    return st


def _auto():
    w = _inp.get('auto_preview')
    return bool(w and w.value)


def _preview_wanted():
    return _auto() or (_preview_snap is not None and _snapshot() == _preview_snap)


def _remember(st):
    _store['last'] = st
    add_history(_store, st)
    _save_store(_store)


_cg = None          # プレビュー表示中のカスタムグラフィックス
_cg_strips = None   # その折れ線 (モデル座標 cm)。値を変えている間はこれを表示し続ける


def cg_clear():
    global _cg
    try:
        if _cg is not None and _cg.isValid:
            _cg.deleteMe()
    except Exception:
        pass
    _cg = None


def cg_show(strips):
    """折れ線をカスタムグラフィックス (画面に線を表示するだけの軽い仕組み) で表示する。"""
    global _cg
    cg_clear()
    if not strips:
        return
    design = adsk.fusion.Design.cast(_app.activeProduct)
    grp = design.rootComponent.customGraphicsGroups.add()
    flat, lengths = [], []
    for st in strips:
        if len(st) < 2:
            continue
        for p in st:
            flat.extend(p)
        lengths.append(len(st))
    coords = adsk.fusion.CustomGraphicsCoordinates.create(flat)
    lines = grp.addLines(coords, [], True, lengths)
    lines.color = adsk.fusion.CustomGraphicsSolidColorEffect.create(adsk.core.Color.create(0, 120, 215, 255))
    lines.weight = 2.0
    _cg = grp


def preview_strips():
    """今の設定のプレビュー用折れ線 (モデル座標 cm)。スケッチを作らないので軽い。"""
    runs, closed_seg, base_y, st, _ = build_geometry()
    sk = _target_sketch()           # 新しいスケッチはプレビューの終わりに自動で取り消される
    mp = mapper(current_mapping(sk, st))
    s2m = sk.sketchToModelSpace
    P = adsk.core.Point3D.create
    out = []
    for strip in sketch_strips(runs, closed_seg, base_y, mp):
        q = [s2m(P(t[0] / 10.0, t[1] / 10.0, (t[2] if len(t) == 3 else 0.0) / 10.0)) for t in strip]
        out.append([(p.x, p.y, p.z) for p in q])
    d = _sweep_wanted(st)
    if d > 0 and out:                # ばねの線の太さが分かるように、両端に断面の円を出す
        a, b = out[0], out[-1]
        rings = [ring_points(a[0], a[1], d / 20.0), ring_points(b[-1], b[-2], d / 20.0)]
        out.extend(r for r in rings if r)
    return out


def ring_points(p, q, radius, n=32):
    """p を中心に、p から q への向きに垂直な円の折れ線。"""
    t = _norm(tuple(q[i] - p[i] for i in range(3)))
    if not any(t):
        return None
    u = _norm(_cross(t, (0.0, 0.0, 1.0) if abs(t[2]) < 0.9 else (1.0, 0.0, 0.0)))
    w = _cross(t, u)
    out = []
    for i in range(n + 1):
        c, s = radius * math.cos(TWO_PI * i / n), radius * math.sin(TWO_PI * i / n)
        out.append(tuple(p[j] + c * u[j] + s * w[j] for j in range(3)))
    return out


def custom_warning(st):
    """エラーではないが気づいてほしいこと (式に変数がない、軸穴が大きすぎる など)。"""
    if st.get('preset') == 'involute' and st.get('inv_mode') == 'gear':
        try:
            m, z = _val('inv_m', 10.0), int(_inp['inv_z'].value)
            bore = _val('gear_bore', 10.0)
            df = m * z - 2.5 * m
            if 0 < bore < df and (df - bore) / 2.0 < m:
                return T('warn_thin_wall', '{:g}'.format(round((df - bore) / 2.0, 3)))
        except Exception:
            pass
        return ''
    if st.get('preset') not in CUSTOM_LIKE:
        return ''
    try:
        m = 'param3' if st.get('preset') == 'curve3d' else st.get('custom_mode', 'y')
        if m == 'y':
            if 'x' not in _compile(st['expr_y']).co_names:
                return T('warn_novar', 'x')
        elif m in ('param', 'param3'):
            names = set(_compile(st['expr_px']).co_names) | set(_compile(st['expr_py']).co_names)
            if m == 'param3':
                names |= set(_compile(st.get('expr_pz', '0')).co_names)
            if not names & {'t', 'theta', 'th'}:
                return T('warn_novar', 't')
    except Exception:
        pass
    return ''


class Cancelled(Exception):
    pass


def _draw_current(geom=None, progress=None, out=None):
    """out に辞書を渡すと、描いたスケッチ・曲線・グループ id を入れて返す (押し出し用)。"""
    runs, closed_seg, base_y, st, _ = geom or build_geometry()
    sk = _target_sketch()
    m = current_mapping(sk, st)
    mp = mapper(m)
    edit_sk = _edit_sketch()
    if edit_sk is not None and sk.entityToken == edit_sk.entityToken:
        gid = _edit['gid']
        _delete_group(sk, gid)      # 元の曲線を消して描き直す
    else:
        gid = str(uuid.uuid4())
    made = []
    sk.isComputeDeferred = True
    try:
        if closed_seg is not None:
            draw_closed_custom(sk, closed_seg, st['curve_type'], made, mp)
        else:
            draw_runs(sk, runs, base_y, made, mp, progress)
        _tag(made, gid, dict(st, _map=list(m)))   # 再編集のときに同じ位置に描けるよう変換も記録
    finally:
        sk.isComputeDeferred = False
    if out is not None:
        out.update(sketch=sk, made=made, gid=gid)
    return st


# ================================================================ 歯車の押し出し

def _is_gear_full(st):
    return bool(st) and st.get('preset') == 'involute' and st.get('inv_mode') == 'gear'


def _is_closed_shape(st):
    """押し出しのできる閉じた形か (歯車の歯形 全周・スーパー楕円)。形が増えたらここに加える。"""
    if bool(st) and st.get('preset') == 'indus' and st.get('ik_kind') in ('rack', 'thread'):
        try:
            return float(str(st.get('ik_t', '0')).split()[0]) > 0      # ベースの厚みがあれば閉じた形
        except Exception:
            return False
    return _is_gear_full(st) or (bool(st) and st.get('preset') == 'superellipse')


def _gear_extrude_wanted(st):
    if not _is_closed_shape(st):
        return 0.0
    if _in_sketch_edit():
        return 0.0                                 # スケッチの編集中は押し出せない
    try:
        return _val('gear_thick', 10.0) if 'gear_thick' in _inp else 0.0
    except ValueError:
        return 0.0


def _is_sweepable(st):
    """断面をスイープして立体にできる 3D 曲線か (いまは、つる巻き線だけ)。形が増えたらここに加える。"""
    return bool(st) and st.get('preset') == 'spiral' and st.get('spi_type') == 'helix'


def _sweep_wanted(st):
    """スイープする丸い線の直径 (mm)。スイープしないときは 0。"""
    if not _is_sweepable(st) or _in_sketch_edit():
        return 0.0
    try:
        return _val('sweep_d', 10.0) if 'sweep_d' in _inp else 0.0
    except ValueError:
        return 0.0


def _solid_wanted(st):
    """作成のときに立体 (押し出し・スイープ) も作るか。立体はプレビューに出ないので、作成時に作り直す必要がある。"""
    return _gear_extrude_wanted(st) > 0 or _sweep_wanted(st) > 0


def _old_extrudes(gid):
    """gid の曲線から、このアドインが作った立体 (押し出し・スイープと、スイープ用の平面・断面スケッチ)。
    あとから作ったものを先に消せるよう、タイムラインの新しい順に並べる。"""
    design = adsk.fusion.Design.cast(_app.activeProduct)
    out = []
    for a in design.findAttributes(ATTR_GROUP, 'ext_gid'):
        try:
            f = a.parent
            if a.value == gid and f is not None and f.isValid:
                out.append(f)
        except Exception:
            pass
    try:
        out.sort(key=lambda f: f.timelineObject.index, reverse=True)
    except Exception:
        pass      # タイムラインのないデザイン
    return out


def _has_later_items(features):
    """押し出しのあとに、タイムラインでほかの操作があるか。"""
    design = adsk.fusion.Design.cast(_app.activeProduct)
    try:
        tl = design.timeline
        last = max(f.timelineObject.index for f in features)
        return last < tl.count - 1
    except Exception:
        return False


def make_gear_extrude(sk, made, gid, thick_mm, gdir, flip):
    """歯車の外形 (と軸穴) の内側を押し出して、新しいボディを作る。"""
    mine = set()
    for e in made:
        try:
            mine.add(e.entityToken)
        except Exception:
            pass
    coll = adsk.core.ObjectCollection.create()
    for prof in sk.profiles:
        try:
            outer = [lp for lp in prof.profileLoops if lp.isOuter]
            if not outer:
                continue
            curves_ = list(outer[0].profileCurves)
            # 軸穴の円の内側 (外周が円 1 本だけの領域) は押し出さない
            if len(curves_) < 2:
                continue
            if all(pc.sketchEntity.entityToken in mine for pc in curves_):
                coll.add(prof)
        except Exception:
            pass
    if coll.count == 0:
        raise ValueError(T('err_no_profile'))
    comp = sk.parentComponent
    ext = comp.features.extrudeFeatures
    inp = ext.createInput(coll, adsk.fusion.FeatureOperations.NewBodyFeatureOperation)
    dist = adsk.core.ValueInput.createByReal(thick_mm / 10.0)
    if gdir == 'sym':
        inp.setSymmetricExtent(dist, True)          # 合計の厚みを指定
    else:
        d = adsk.fusion.ExtentDirections.NegativeExtentDirection if flip else \
            adsk.fusion.ExtentDirections.PositiveExtentDirection
        inp.setOneSideExtent(adsk.fusion.DistanceExtentDefinition.create(dist), d)
    feat = ext.add(inp)
    try:
        feat.attributes.add(ATTR_GROUP, 'ext_gid', gid)
    except Exception:
        pass
    log('gear extrude: {} mm ({}{})'.format(thick_mm, gdir, ', flip' if flip else ''))
    return feat


# ================================================================ スイープ (ばね)

def _sweep_path(comp, made):
    coll = adsk.core.ObjectCollection.create()
    for e in made:
        coll.add(e)
    try:
        # 自分が描いた線だけを経路にする (スケッチの中で、ほかの線とつながっていても巻き込まない)
        return adsk.fusion.Path.create(coll, adsk.fusion.ChainedCurveOptions.noChainedCurves)
    except Exception:
        log_exc('Path.create (falling back to chained path)')
        return comp.features.createPath(made[0], True)


def _sweep_plane(comp, path, curve):
    """経路の始めの点を通り、経路に垂直な作図平面。"""
    planes = comp.constructionPlanes
    inp = planes.createInput()
    design = adsk.fusion.Design.cast(_app.activeProduct)
    if design.designType == adsk.fusion.DesignTypes.DirectDesignType:
        # タイムラインのないデザインでは「パス上の平面」が使えないので、位置と向きから直接作る
        ev = curve.worldGeometry.evaluator
        _, t0, _t1 = ev.getParameterExtents()
        _, p = ev.getPointAtParameter(t0)
        _, t = ev.getTangent(t0)
        inp.setByPlane(adsk.core.Plane.create(p, t))
    else:
        inp.setByDistanceOnPath(path, adsk.core.ValueInput.createByReal(0))
    return planes.add(inp)


def make_wire_sweep(sk, made, gid, dia_mm):
    """描いた 3D 曲線に円の断面をスイープして、新しいボディを作る。作れなければ途中の平面・スケッチを残さない。"""
    comp = sk.parentComponent
    done = []                       # 作った順 (平面, 断面スケッチ, スイープ)
    t0 = time.time()
    try:
        path = _sweep_path(comp, made)
        plane = _sweep_plane(comp, path, made[0])
        done.append(plane)
        psk = comp.sketches.add(plane)
        done.append(psk)
        psk.name = T('sweep_sketch_name')
        # 平面が経路のどちらの端にできたかは、平面からの離れ (z) の小さい方で見分ける
        ends = [psk.modelToSketchSpace(sk.sketchToModelSpace(sp.geometry))
                for sp in (made[0].startSketchPoint, made[-1].endSketchPoint)]
        c = min(ends, key=lambda q: abs(q.z))
        psk.sketchCurves.sketchCircles.addByCenterRadius(adsk.core.Point3D.create(c.x, c.y, 0), dia_mm / 20.0)
        sweeps = comp.features.sweepFeatures
        inp = sweeps.createInput(psk.profiles.item(0), path, adsk.fusion.FeatureOperations.NewBodyFeatureOperation)
        inp.orientation = adsk.fusion.SweepOrientationTypes.PerpendicularOrientationType
        feat = sweeps.add(inp)
        done.append(feat)
        if feat.bodies.count == 0:
            raise RuntimeError('sweep made no body')
    except Exception:
        log_exc('wire sweep')
        for e in reversed(done):
            try:
                if e.isValid:
                    e.deleteMe()
            except Exception:
                log_exc('clean up after failed sweep')
        raise ValueError(T('err_sweep_fail'))
    for e in done:
        try:
            e.attributes.add(ATTR_GROUP, 'ext_gid', gid)
        except Exception:
            log_exc('tag sweep')
    try:
        for b in feat.bodies:
            b.attributes.add(ATTR_GROUP, 'body_gid', gid)      # ボディを選んで再編集できるように
    except Exception:
        log_exc('tag body')
    for e, attr in ((plane, 'isLightBulbOn'), (psk, 'isVisible')):
        try:
            setattr(e, attr, False)          # 作図用の平面と断面は隠しておく
        except Exception:
            pass
    log('wire sweep: d={} mm, {} curve(s), {:.1f} s'.format(dia_mm, len(made), time.time() - t0))
    return feat


# ================================================================ イベント

class ExecuteHandler(adsk.core.CommandEventHandler):
    def notify(self, args):
        global _drawn_state, _cg_strips
        _drawn_state = None
        cg_clear()
        _cg_strips = None
        try:
            geom = build_geometry()
            ents, pts = estimate_cost(geom[0], geom[1])
            if needs_heavy_confirm(geom[0], ents, pts):
                _store['last'] = geom[3]        # 取りやめても値は次回に残す
                _save_store(_store)
                res = _ui.messageBox(T('warn_heavy', ents, pts), T('cmd_name'),
                                     adsk.core.MessageBoxButtonTypes.YesNoButtonType,
                                     adsk.core.MessageBoxIconTypes.WarningIconType)
                if res != adsk.core.DialogResults.DialogYes:
                    args.executeFailed = True
                    args.executeFailedMessage = T('msg_heavy_cancel')
                    return
            log('execute: curves={} points={}'.format(ents, pts))
            # 再編集: このアドインが作った押し出しを作り直す (A 案)。線を消す前に押し出しを消す
            # (確認は進み具合の表示より前に出す。同時に出すと確認の画面が押せなくなるため)
            edit_sk = _edit_sketch()
            old = _old_extrudes(_edit['gid']) if (_edit and edit_sk is not None) else []
            if old:
                if _has_later_items(old):
                    res = _ui.messageBox(T('confirm_regen_sweep' if _is_sweepable(_edit['state']) else 'confirm_regen'), T('cmd_name'),
                                         adsk.core.MessageBoxButtonTypes.YesNoButtonType,
                                         adsk.core.MessageBoxIconTypes.WarningIconType)
                    if res != adsk.core.DialogResults.DialogYes:
                        args.executeFailed = True
                        args.executeFailedMessage = T('msg_regen_cancel')
                        return
                for f in old:
                    try:
                        if f.isValid:        # 先に消したものと一緒に消えていることがある
                            f.deleteMe()
                    except Exception:
                        log_exc('delete old extrude')
                log('re-edit: removed {} old extrude(s)'.format(len(old)))
            pd = None
            prog = None
            if ents >= 20:
                # 進み具合 (作成した曲線の本数 / 全体) を表示し、中止もできるようにする
                pd = _ui.createProgressDialog()
                pd.isCancelButtonShown = True
                pd.show(T('progress_title'), T('progress_msg'), 0, ents, 0)

                def prog(n):
                    pd.progressValue = min(n, ents)
                    adsk.doEvents()
                    if pd.wasCancelled:
                        raise Cancelled()
            out = {}
            try:
                st = _draw_current(geom, prog, out)
            finally:
                if pd is not None:
                    pd.hide()
            thick = _gear_extrude_wanted(st)
            if thick > 0:
                v = read_numbers(st)
                make_gear_extrude(out['sketch'], out['made'], out['gid'], thick, v['gear_dir'], v['gear_flip'])
            wire = _sweep_wanted(st)
            if wire > 0:
                _remember(st)                # スイープに失敗しても曲線は残るので、設定も先に残す
                make_wire_sweep(out['sketch'], out['made'], out['gid'], wire)
            _remember(st)
            log('execute: done')
        except Cancelled:
            log('execute: cancelled by user')
            args.executeFailed = True
            args.executeFailedMessage = T('msg_cancelled')
        except ValueError as ex:
            _ui.messageBox(str(ex), T('cmd_name'))
        except Exception:
            log_exc('execute')
            _ui.messageBox('{}:\n{}'.format(T('err_generic'), traceback.format_exc()), T('cmd_name'))


_cg_pending = None   # 次に表示する線 (プレビューの処理が終わってから描く)
_pv_skipped = False  # 重いためスケッチのプレビューを省いたか
_pv_lined = False    # スケッチ方式だが、時間がかかるため線で表示したか
_cmd = None          # 実行中のコマンド (プレビューのやり直しに使う)
_reshow_count = 0    # 値を変えずに前回の線を表示し直した回数 (繰り返しを止めるため)


def pv_mode():
    return (_store or {}).get('pv_mode2', 'graphics')


class PreviewHandler(adsk.core.CommandEventHandler):
    """「線で表示」: スケッチを作らず、線 (カスタムグラフィックス) を表示する。線はプレビューの処理が
    終わったあとに描く (処理の中で描くと Fusion に取り消されることがあるため)。値を変えている間は前回の線を残す。
    「スケッチで表示」: 従来どおり、スケッチに描いてプレビューする。"""
    def notify(self, args):
        global _drawn_state, _cg_strips, _cg_pending
        _drawn_state = None
        wanted = _preview_wanted()
        try:
            lined = False
            if pv_mode() == 'sketch' and wanted:
                geom = build_geometry()
                ents, pts = estimate_cost(geom[0], geom[1])
                # 歯車 (全周) や曲線の多い形は、スケッチに描くと 1 回に十秒以上かかり、ダイアログも重くなる。
                # そのときは、この回だけ線で表示する (設定は変えない)
                lined = (ents <= HEAVY_ENTITIES and pts <= HEAVY_POINTS
                         and (ents > SLOW_ENTITIES or pts > SLOW_POINTS or _is_gear_full(geom[3])
                              or (geom[1] is not None and len(geom[1]) > SLOW_CLOSED_POINTS)))
            globals()['_pv_lined'] = lined
            if pv_mode() == 'sketch' and not lined:
                cg_clear()
                _cg_strips = None
                if wanted:
                    if ents > HEAVY_ENTITIES or pts > HEAVY_POINTS:
                        # 重いときはスケッチのプレビューを省く (作成時に進み具合を出して確認する)
                        globals()['_pv_skipped'] = True
                        log('preview(sketch): skipped, too heavy ({} curves, {} points)'.format(ents, pts))
                    else:
                        globals()['_pv_skipped'] = False
                        st = _draw_current(geom)
                        if not _solid_wanted(st):
                            args.isValidResult = True     # 値を変えずに「作成」したら、このプレビューをそのまま使う
                        _drawn_state = st
                        log('preview(sketch): drawn')
                    _app.fireCustomEvent(EVT_CG, '')   # 向きの表示などを更新する
                return
            if wanted:
                _cg_pending = preview_strips()
                log('preview(lines): {} strips, {} points'.format(len(_cg_pending), sum(len(x) for x in _cg_pending)))
            elif _cg_strips:
                # 前回のプレビューを表示し直す。まだ見えているときは何もしない
                # (描き直すと Fusion がプレビューをやり直し、繰り返しが止まらなくなるため)
                if _cg is not None and _cg.isValid:
                    return
                if globals()['_reshow_count'] >= 2:
                    return
                globals()['_reshow_count'] += 1
                _cg_pending = _cg_strips
            else:
                return
            _app.fireCustomEvent(EVT_CG, '')
        except Exception:
            log_exc('preview')
            cg_clear()
            _cg_strips = None   # エラー表示は validateInputs 側で行う


class CgHandler(adsk.core.CustomEventHandler):
    """プレビューの処理が終わったあとで、線を表示する。表示できなければスケッチ方式に切り替える。"""
    def notify(self, args):
        try:
            self._notify(args)
        finally:
            keep_selection_focus()

    def _notify(self, args):
        global _cg_strips, _cg_pending
        strips, _cg_pending = _cg_pending, None
        if not _inp:
            return
        if strips is None:
            refresh_status()      # スケッチ方式のプレビューのあと: 向きの表示などを更新
            return
        try:
            if strips == _cg_strips and _cg is not None and _cg.isValid:
                # 同じ線がもう見えている。描き直すと Fusion がプレビューをやり直し、
                # 繰り返しが止まらなくなるため、描き直さない
                refresh_status()
                return
            cg_show(strips)
            _cg_strips = strips
            try:
                _app.activeViewport.refresh()
            except Exception:
                pass
            log('lines shown: valid={}'.format(_cg is not None and _cg.isValid))
            refresh_status()
            apply_dialog_size()
        except Exception:
            log_exc('show preview lines')
            log('switching preview method to sketch')
            _store['pv_mode2'] = 'sketch'
            _save_store(_store)
            w = _inp.get('pv_mode')
            if w is not None:
                _select_key(w, PVMODE_KEYS, 'sketch')
            try:
                if _cmd is not None:
                    _cmd.doExecutePreview()
            except Exception:
                log_exc('doExecutePreview')


def _select_key(dd, keys, key):
    global _loading
    old = _loading
    _loading = True
    try:
        dd.listItems.item(keys.index(key)).isSelected = True
    finally:
        _loading = old


class ValidateHandler(adsk.core.ValidateInputsEventHandler):
    def notify(self, args):
        box = _inp.get('status')
        if box is None:
            return
        args.areInputsValid = refresh_status()


_TEXT_IDS = ('gear_ext_note', 'sweep_note', 'hd_row_waves', 'hd_row_curves', 'status', 'err_box', 'pv_status', 'dir_info', 'formula_msg', 'edit_msg', 'fav_msg',
             'edit_info', 'edit_banner', 'wave_desc', 'about', 'disclaimer', 'help', 'lic_hint', 'where', 's3d_desc', 'ck_desc', 'ik_desc', 'hd_r3_x', 'hd_r3_y', 'hd_r3_z')
_text_cache = {}   # 最後に書いた文字 (Fusion は書いた HTML を書き換えて返すため、読み返して比べない)


def _set_text(k, text, visible=None):
    w = _inp.get(k)
    if w is None:
        return
    # 同じ文字を書き直すと Fusion がプレビューをやり直し、繰り返しが止まらなくなるため、
    # 前回書いた文字と違うときだけ書く
    if _text_cache.get(k) != text:
        _text_cache[k] = text     # 先に覚える (書くと Fusion がすぐ入力変更の通知を出し、ここへ戻ってくるため)
        w.formattedText = text
    if visible is not None:
        _show(w, visible)


def refresh_status():
    """計算結果・エラー・注意・プレビューの状態を表示し直す。入力が正しければ True。"""
    err = ''
    try:
        g = build_geometry()
        _set_text('status', g[4])
        ok = True
        warn = custom_warning(g[3])
        if warn:
            _set_text('err_box', '<span style="color:#b60">⚠ {}</span>'.format(warn), True)
        else:
            _set_text('err_box', '', False)
        if pv_mode() == 'sketch' and _pv_lined and (_auto() or _snapshot() == _preview_snap):
            pv = '<span style="color:#b60">{}</span>'.format(T('pv_lined'))
        elif _auto() and pv_mode() == 'sketch' and _pv_skipped:
            pv = '<span style="color:#b60">{}</span>'.format(T('pv_heavy'))
        elif _auto():
            pv = T('pv_auto')
        elif _preview_snap is None and not _cg_strips:
            pv = '<span style="color:#b60">{}</span>'.format(T('pv_never'))
        elif pv_mode() == 'sketch' and _pv_skipped and _snapshot() == _preview_snap:
            pv = '<span style="color:#b60">{}</span>'.format(T('pv_heavy'))
        elif _snapshot() == _preview_snap:
            pv = '<span style="color:#080">{}</span>'.format(T('pv_fresh'))
        elif _cg_strips:
            pv = '<span style="color:#b60">{}</span>'.format(T('pv_kept'))
        else:
            pv = '<span style="color:#b60">{}</span>'.format(T('pv_stale'))
    except Exception as ex:
        err = str(ex)
        ok = False
        msg = '<span style="color:#d00"><b>⚠ {}</b></span>'.format(err)
        _set_text('status', msg)
        _set_text('err_box', msg, True)     # 寸法の欄の下にも出す (上の表示が見えないときのため)
        pv = '<span style="color:#d00">{}<br>⚠ {}</span>'.format(T('pv_invalid'), err)
    _set_text('pv_status', pv)
    _set_text('dir_info', dir_text())
    return ok


class InputChangedHandler(adsk.core.InputChangedEventHandler):
    def notify(self, args):
        cid = args.input.id
        if cid.startswith('tb_'):
            tool_button(cid)
            return
        try:
            try:
                ot = args.input.objectType
                if ot == adsk.core.GroupCommandInput.classType():
                    globals()['_layout_dirty'] = True     # 欄を手で開閉した
                elif cid == 'APITabBar':
                    refit_dialog_later()                  # タブを切り替えた (この id で届く)
            except Exception:
                pass
            if cid not in _TEXT_IDS:
                _note_group(args.input)
            self._notify(args)
        finally:
            update_toggle_texts()
            apply_dialog_size()
            keep_selection_focus()

    def _notify(self, args):
        global _preview_snap, _edit, _reopen_edit, _fav_auto
        cid = args.input.id
        if cid in _TEXT_IDS:
            return      # 表示用の文字を書き換えただけ (値の変更ではない)
        globals()['_reshow_count'] = 0
        if cid == 'preview_btn':
            try:
                _preview_snap = _snapshot()
            except Exception:
                _preview_snap = None
            return
        if cid == 'auto_preview':
            _store['auto_preview'] = _auto()
            _save_store(_store)
            return
        if cid == 'pv_mode':
            _store['pv_mode2'] = PVMODE_KEYS[_selected_index(_inp['pv_mode'])]
            _save_store(_store)
            log('preview method -> {}'.format(_store['pv_mode2']))
            cg_clear()
            globals()['_cg_strips'] = None
            return
        if cid in ('dlg_w', 'dlg_h'):
            keys = DLG_WIDTH_KEYS if cid == 'dlg_w' else DLG_MODES
            _store[cid] = keys[_selected_index(_inp[cid])]
            _save_store(_store)
            px = _inp.get(cid + '_px')
            if px is not None:
                _show(px, _store[cid] == 'custom')
            globals()['_layout_dirty'] = True
            return
        if cid == 'show_tips':
            _store['show_tips'] = bool(_inp['show_tips'].value)
            _save_store(_store)
            return
        if cid == 'rot3_step':
            _store['rot3_step'] = _clamp(_inp['rot3_step'].value, ROT3D_STEP_MIN, ROT3D_STEP_MAX, ROT3D_STEP_DEF)
            _save_store(_store)
            update_rot3d_btn_texts()
            return
        if cid in ('dlg_w_px', 'dlg_h_px'):
            try:
                lo, hi = (DLG_W_MIN, DLG_W_MAX) if cid == 'dlg_w_px' else (DLG_H_MIN, DLG_H_MAX)
                _store[cid] = _clamp(_inp[cid].value, lo, hi, 500 if cid == 'dlg_w_px' else 700)
                _save_store(_store)
                globals()['_layout_dirty'] = True
            except Exception:
                log_exc('dialog size')
            return
        if _loading:
            return
        try:
            if cid.startswith('pb_'):
                _set_preset(cid[3:])   # 押したボタンだけをオンに (同じボタンを押してもオンのまま)
                if cid == 'pb_mod':
                    if _carrier_saved is None:
                        _fit_carrier()
                else:
                    _restore_carrier()
                cid = 'preset'
            if cid in ('preset', 'amp_mode', 'period_mode', 'phase_unit', 'custom_mode', 'close_base',
                       'cyc_type', 'cyc_size', 'inv_mode', 'gear_dir', 'mod_type', 'spi_type',
                       'combo_op', 'combo_use3', 'ck_kind', 'ik_kind', 'ik_law', 'ik_pat', 'ik_thr', 'ik_side'):
                if cid == 'preset' and 'formula_msg' in _inp:
                    _inp['formula_msg'].formattedText = ''
                if cid == 'ck_kind':
                    apply_classic_defaults()       # 種類を選んだら代表的な値を入れる
                if cid == 'ik_kind':
                    apply_indus_defaults()
                update_visibility()

            elif cid == 'edit_target':
                sel = _inp['edit_target']
                if sel.selectionCount > 0:
                    info = edit_info_of(sel.selection(0).entity)
                    if info:
                        _edit = info
                        write_state(info['state'])
                        _inp['edit_msg'].formattedText = ''
                    else:
                        _inp['edit_msg'].formattedText = '<span style="color:#d00">{}</span>'.format(T('err_not_fc'))
                    _clear_selection(sel)   # 選んだ曲線は描き直しで消えるので、選択は外しておく
                update_edit_ui()

            elif cid == 'edit_cancel':
                _edit = None
                update_edit_ui()

            elif cid == 's3d_sample':
                _apply_sample3d()
                update_s3d_desc()

            elif cid in SWAP3D_IDS:
                swap_exprs3d(cid)

            elif cid in ROT3D_BTNS:
                step_rot3d(cid)

            elif cid in ('expr_px', 'expr_py', 'expr_pz'):
                update_s3d_desc()

            elif cid in ('to_formula', 'cyc_formula', 'inv_formula', 'spi_formula', 'se_formula', 'ck_formula'):
                st = read_state()
                v = read_numbers(st)
                if st['preset'] in CURVE_PRESETS:
                    f = curve_to_formula(v)
                    f.setdefault('custom_mode', 'param')
                    f.update(preset='custom', curve_type='spline', limit='100000')
                else:
                    f = preset_to_formula(v)
                _store['formula_origin'] = st          # 戻れなかったときのために覚えておく
                _save_store(_store)
                write_state(f)
                _inp['formula_msg'].formattedText = ''

            elif cid == 'back_params':
                st = read_state()
                upd = formula_to_state(st)
                if upd:
                    write_state(upd)
                    _inp['formula_msg'].formattedText = '<span style="color:#080">{}</span>'.format(
                        T('msg_back_ok', preset_name(upd['preset'])))
                else:
                    origin = _store.get('formula_origin')
                    if origin and origin.get('preset') != 'custom':
                        keep = {k: st[k] for k in ('custom_mode', 'expr_y', 'x_start', 'x_end', 'expr_px',
                                                   'expr_py', 'expr_pz', 'expr_r', 't_start', 't_end', 'count',
                                                   'curve_type', 'closed', 'limit')}
                        write_state(dict(DEFAULTS, **dict(origin, **keep)))
                        msg = T('msg_back_fail')
                    else:
                        msg = T('msg_back_none')
                    _inp['formula_msg'].formattedText = '<span style="color:#b60">{}</span>'.format(msg)

            elif cid == 'lang':
                code = LANGS[_selected_index(_inp['lang'])][0]
                if code != _store.get('lang', 'auto'):
                    _store['lang'] = code
                    _store['last'] = read_state()   # 開き直しても値を残す
                    _save_store(_store)
                    _reopen_edit = dict(_edit, state=read_state()) if _edit else None
                    apply_lang(_store)
                    _update_command_texts()      # ダイアログのタイトルも新しい言語にしておく
                    _app.fireCustomEvent(EVT_REOPEN, '')

            elif cid == 'history':
                i = _selected_index(_inp['history'])
                if i > 0:
                    # 一覧は作り直さず、選んだ設定を表示したままにする
                    write_state(dict(DEFAULTS, **_store['history'][i - 1]['state']))
                    _select_first(_inp['favorites'])     # お気に入りの選択と名前は解除
                    _fav_auto = True

            elif cid == 'favorites':
                i = _selected_index(_inp['favorites'])
                if i > 0:
                    fav = _store['favorites'][i - 1]
                    write_state(dict(DEFAULTS, **fav['state']))
                    _select_first(_inp['history'])       # 履歴の選択は解除
                    _fav_auto = False
                    _inp['fav_name'].value = fav['name']

            elif cid == 'fav_save':
                name = _inp['fav_name'].value.strip() or default_fav_name(read_state())
                favs = [f for f in _store['favorites'] if f['name'] != name]
                favs.insert(0, {'name': name, 'state': read_state()})
                _store['favorites'] = favs
                _save_store(_store)
                _fav_auto = False
                _inp['fav_name'].value = name
                refresh_lists(_store, fav_sel=name)
                _inp['fav_msg'].formattedText = T('msg_fav_saved', name)

            elif cid == 'fav_delete':
                name = _inp['fav_name'].value.strip()
                before = len(_store['favorites'])
                _store['favorites'] = [f for f in _store['favorites'] if f['name'] != name]
                if len(_store['favorites']) < before:
                    _save_store(_store)
                    refresh_lists(_store)
                    _inp['fav_msg'].formattedText = T('msg_fav_deleted', name)
                else:
                    _inp['fav_msg'].formattedText = T('msg_fav_notfound')

            elif cid == 'fav_name':
                # 自分で名前を入れたら自動の名前で上書きしない (空にすると自動に戻る)
                _fav_auto = not _inp['fav_name'].value.strip()

            elif cid in ('open_help', 'open_help_s'):
                open_help()

            elif cid == 'open_license':
                open_license()

            elif cid == 'open_notice':
                open_notice()

            elif cid == 'reset':
                keep_preset = read_state()['preset']
                write_state(dict(DEFAULTS, preset=keep_preset))

            # 振幅・周期・位相の別の表し方を常にそろえておく (指定方法を切り替えても値が合うように)
            sync_all()
            refresh_status()
            if cid not in ('fav_name', 'fav_save', 'favorites'):
                update_fav_name()
        except Exception:
            log_exc('input changed ({})'.format(cid))
            _ui.messageBox('{}:\n{}'.format(T('err_generic'), traceback.format_exc()), T('cmd_name'))


class PreSelectHandler(adsk.core.SelectionEventHandler):
    """「編集する曲線」で、関数カーブで作ったものではないボディを選べないようにする。
    選べるままだと、部品の面に描いた曲線を選ぼうとしたときに、下にある部品のほうが選ばれてしまうため。"""
    def notify(self, args):
        try:
            body = adsk.fusion.BRepBody.cast(args.selection.entity)
            if body and not _curve_of_body(body):
                args.isSelectable = False
        except Exception:
            log_exc('pre-select')


class DestroyHandler(adsk.core.CommandEventHandler):
    def notify(self, args):
        global _drawn_state, _preview_snap, _edit
        try:
            # プレビューをそのまま確定した場合 (execute が呼ばれない) も履歴に残す
            if (_drawn_state is not None and args.terminationReason ==
                    adsk.core.CommandTerminationReason.CompletedTerminationReason):
                _remember(_drawn_state)
        except Exception:
            pass
        _drawn_state = None
        _preview_snap = None
        _edit = None
        cg_clear()
        globals()['_cg_strips'] = None
        globals()['_cg_pending'] = None
        globals()['_cmd'] = None
        _inp.clear()
        _text_cache.clear()


# ================================================================ ダイアログの大きさ・欄の折りたたみ

DLG_WIDTHS = {'narrow': 420, 'normal': 500, 'wide': 640}
_tab_groups = {}     # タブの id -> そのタブの欄 (グループ) の id の並び
_last_group = None   # 最後に操作した欄の id (「今の欄に合わせる」で開いておく欄)


def _clamp(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except Exception:
        return default


def _dlg_width():
    st = _store or {}
    key = st.get('dlg_w', 'normal')
    if key == 'custom':
        return _clamp(st.get('dlg_w_px'), DLG_W_MIN, DLG_W_MAX, 500)
    return DLG_WIDTHS.get(key, 500)


def _dlg_mode():
    m = (_store or {}).get('dlg_h', 'screen')
    return m if m in DLG_MODES else 'screen'


def _dpi_scale():
    """画面の拡大率 (Windows の表示スケール。125% なら 1.25)。分からなければ 1。"""
    try:
        import ctypes
        dpi = ctypes.windll.user32.GetDpiForSystem()
        return max(1.0, dpi / 96.0) if dpi else 1.0
    except Exception:
        return 1.0


_size_logged = None


def _screen_height():
    """ダイアログを画面の縦に収める高さ (ピクセル)。ビューの高さの 85%。
    以前は「ビューの高さ − 40」で、開く欄によってはダイアログの下の端 (作成ボタン) が画面の外に出ていた。"""
    global _size_logged
    try:
        vh = int(_app.activeViewport.height)
    except Exception:
        vh = 800
    sc = _dpi_scale()
    # 画面の 85% を上限にする (はみ出して「作成」ボタンが隠れないように。中身が多いときはダイアログの中でスクロール)
    h = max(300, int(vh * 0.85))
    if _size_logged != (vh, sc):
        _size_logged = (vh, sc)
        log('dialog height: viewport {} px, scale {:.2f} -> {} px'.format(vh, sc, h))
    return h


def apply_dialog_size(force=False):
    """選んだ大きさにする。欄の表示や開閉が変わったとき (Fusion が勝手に広げるとき) だけ合わせ直す。
    変わっていないのに合わせ直すと、ダイアログのスクロールが一番上に戻ってしまう。"""
    global _layout_dirty
    if _cmd is None or not (force or _layout_dirty):
        return
    _layout_dirty = False
    if not force:
        refit_dialog_later()        # このあとで Fusion が広げることがあるので、少し待ってもう一度合わせる
    try:
        mode = _dlg_mode()
        if mode == 'section':
            h = 0                       # 0 = 開いている欄にちょうど合わせる
        elif mode == 'custom':
            h = _clamp(_store.get('dlg_h_px'), DLG_H_MIN, DLG_H_MAX, 700)
        else:
            h = _screen_height()
        _cmd.setDialogSize(_dlg_width(), h)
    except Exception:
        pass      # 古い Fusion には setDialogSize がない


def refit_dialog_later():
    """少し待ってから、ダイアログの大きさを合わせ直す。タブを切り替えたり欄を開いたりすると、Fusion は
    inputChanged のあとで中身に合わせてダイアログを広げるので、その場で合わせるだけでは
    「作成」ボタンが画面の外に出てしまう。"""
    def fire():
        try:
            _app.fireCustomEvent(EVT_SIZE, '')
        except Exception:
            pass
    t = threading.Timer(0.2, fire)
    t.daemon = True
    t.start()


class SizeHandler(adsk.core.CustomEventHandler):
    def notify(self, args):
        apply_dialog_size(True)      # ダイアログが閉じていれば何もしない


def _note_group(inp):
    """操作した入力が入っている欄を覚える。"""
    global _last_group
    try:
        w = inp
        while w is not None:
            if w.objectType == adsk.core.GroupCommandInput.classType():
                _last_group = w.id
                return
            w = w.parentCommandInput
    except Exception:
        pass


def _active_tab():
    for t in _tab_groups:
        w = _inp.get(t)
        try:
            if w is not None and w.isActive:
                return t
        except Exception:
            pass
    return 'tab_main'


_focus_tries = []     # 選択の対象を戻した時刻 (戻す→プレビューのやり直し→戻す、と繰り返さないため)


def keep_selection_focus():
    """開いているタブの選択欄を、画面で選ぶ対象にする。「履歴・編集」タブでは「編集する曲線」、
    「作図」タブでは「描く平面」。プレビューをやり直すと対象が「描く平面」に戻ることがあるため、
    そのつど確かめて、違うときだけ戻す。"""
    tab = _active_tab()
    w = _inp.get({'tab_manage': 'edit_target', 'tab_main': 'plane'}.get(tab))
    try:
        if w is None or not w.isVisible or w.hasFocus:
            return
        now = time.time()
        _focus_tries[:] = [t for t in _focus_tries if now - t < 3.0]
        if len(_focus_tries) >= 3:
            return
        _focus_tries.append(now)
        w.hasFocus = True
        log('selection focus -> {} (ok={})'.format(w.id, w.hasFocus))
    except Exception:
        log_exc('selection focus')


def _set_expanded(tab, keep=None):
    """tab の欄をすべて折りたたむ (keep=None) / すべて開く (keep=True) / keep の欄だけ開く。"""
    for gid in _tab_groups.get(tab, []):
        g = _inp.get(gid)
        if g is None:
            continue
        want = True if keep is True else (gid == keep)
        try:
            if g.isVisible and g.isExpanded != want:
                g.isExpanded = want
                globals()['_layout_dirty'] = True
        except Exception:
            pass


def _any_expanded(tab):
    for gid in _tab_groups.get(tab, []):
        g = _inp.get(gid)
        try:
            if g is not None and g.isVisible and g.isExpanded:
                return True
        except Exception:
            pass
    return False


def update_toggle_texts():
    """開閉ボタンの文字を、次に押したときの動作にする。"""
    for tab in _tab_groups:
        b = _inp.get('tb_' + tab)
        if b is None:
            continue
        text = T('tb_collapse_all') if _any_expanded(tab) else T('tb_expand_all')
        try:
            if b.text != text:
                b.text = text
        except Exception:
            pass


def tool_button(cid):
    """各タブの一番上の開閉ボタン。cid = tb_<タブ>。開いている欄があればすべて折りたたみ、なければすべて開く。"""
    tab = cid[3:]
    _set_expanded(tab, None if _any_expanded(tab) else True)
    update_toggle_texts()
    apply_dialog_size()


DLG_MODES = ['screen', 'section', 'custom']
DLG_WIDTH_KEYS = ['narrow', 'normal', 'wide', 'custom']
DLG_W_MIN, DLG_W_MAX = 350, 1200
DLG_H_MIN, DLG_H_MAX = 250, 2000


class ReopenHandler(adsk.core.CustomEventHandler):
    """言語を切り替えたとき、ダイアログを閉じて新しい言語で開き直す。"""
    def notify(self, args):
        try:
            _ui.terminateActiveCommand()
            _update_command_texts()
            cmd_def = _ui.commandDefinitions.itemById(CMD_ID)
            if cmd_def:
                cmd_def.execute()
        except Exception:
            _ui.messageBox('{}:\n{}'.format(T('err_generic'), traceback.format_exc()), T('cmd_name'))


def _icon(key):
    return os.path.join(RES_DIR, 'presets', key)


class CreatedHandler(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        global _store, _preview_snap, _drawn_state, _edit, _reopen_edit
        try:
            _store = _load_store()
            apply_lang(_store)
            _preview_snap = None
            _drawn_state = None
            s = _store['last']
            # 関数カーブの曲線を選んでからコマンドを開いた場合は、その曲線の編集にする
            _edit, _reopen_edit = _reopen_edit, None
            if not _edit:
                try:
                    log('selected before opening: {}'.format(
                        [_ui.activeSelections.item(i).entity.objectType for i in range(_ui.activeSelections.count)]))
                    for i in range(_ui.activeSelections.count):
                        info = edit_info_of(_ui.activeSelections.item(i).entity)
                        if info:
                            _edit = info
                            s = info['state']
                            break
                except Exception:
                    pass
            cmd = args.command
            globals()['_cmd'] = cmd
            globals()['_last_dirs'] = None
            cmd.setDialogInitialSize(DLG_WIDTHS.get(_store.get('dlg_w', 'normal'), 500), 700)
            cmd.okButtonText = T('ok_button')
            ins = cmd.commandInputs
            _inp.clear()
            _text_cache.clear()
            VI = adsk.core.ValueInput.createByString

            def tip(w, k):
                """マウスを重ねたときの説明。"""
                t = _STR.get('tt_' + k)
                if t:
                    w.tooltip = T(k) if k in _STR else w.name
                    w.tooltipDescription = T('tt_' + k)
                _inp[k] = w
                return w

            def value(parent, k, unit, like=None):
                """like: 名前と説明を借りる項目 (同じ値を別の単位で入れる欄)。"""
                if like:
                    w = parent.addValueInput(k, T(like), unit, VI(str(s[k])))
                    w.tooltip = T(like)
                    w.tooltipDescription = T('tt_' + like)
                    _inp[k] = w
                    return w
                return tip(parent.addValueInput(k, T(k), unit, VI(str(s[k]))), k)

            def string(parent, k, tt=None, label=None):
                w = parent.addStringValueInput(k, label or T(k), str(s[k]))
                _inp[k] = w
                if tt:
                    w.tooltip = label or T(k)
                    w.tooltipDescription = T(tt)
                return w

            def dropdown(parent, k):
                keys, prefix = CHOICES[k]
                w = parent.addDropDownCommandInput(k, T(k), adsk.core.DropDownStyles.TextListDropDownStyle)
                for key in keys:
                    w.listItems.add(T(prefix + key), key == s[k])
                return tip(w, k)

            def check(parent, k, val):
                return tip(parent.addBoolValueInput(k, T(k), True, '', bool(val)), k)

            def button(parent, k):
                return tip(parent.addBoolValueInput(k, T(k), False, '', False), k)

            def run_button(parent, k, text_key='btn_run'):
                """項目名と同じ文字をボタンに出さず、ボタンには「実行」などと表示する。"""
                w = button(parent, k)
                try:
                    w.text = T(text_key)
                except Exception:
                    pass
                return w

            def wide_button(parent, k):
                """項目名の列を使わず、ダイアログの幅いっぱいのボタンに項目名そのものを出す。
                長い名前が左の列で途中で切れるのを避ける (履歴・編集タブのボタン)。"""
                w = button(parent, k)
                try:
                    w.text = T(k)
                    w.isFullWidth = True
                except Exception:
                    log_exc('wide button ' + k)
                return w

            cur_tab = ['tab_main']
            _tab_groups.clear()
            globals()['_last_group'] = None

            def toolbar(parent, tab_id):
                """タブの一番上: 欄をまとめて開く / 折りたたむボタン (1 つ。文字は次に押したときの動作)"""
                bid = 'tb_' + tab_id
                b = parent.addBoolValueInput(bid, T('tools'), False, '', False)
                b.tooltip = T('tools')
                b.tooltipDescription = T('tt_tools')
                _inp[bid] = b

            def tab(k, name):
                t = ins.addTabCommandInput(k, name)
                _inp[k] = t
                cur_tab[0] = k
                _tab_groups[k] = []
                toolbar(t.children, k)
                return t.children

            def group(parent, k, name, expanded=True):
                g = parent.addGroupCommandInput(k, name)
                g.isExpanded = expanded
                _inp[k] = g
                _tab_groups[cur_tab[0]].append(k)
                return g.children

            # ================= タブ 1: 作図 (波形・寸法・仕上げ・プレビュー)
            c = tab('tab_main', T('tab_main'))
            _inp['edit_banner'] = c.addTextBoxCommandInput('edit_banner', '', '', 1, True)

            # --- 波形
            gc = group(c, 'grp_wave_sel', T('tab_wave'))
            if _editing_sketch():
                gc.addTextBoxCommandInput('where', T('where'), T('where_val'), 1, True)
            else:
                sel = gc.addSelectionInput('plane', T('plane'), T('plane_prompt'))
                sel.addSelectionFilter('ConstructionPlanes')
                sel.addSelectionFilter('PlanarFaces')
                sel.setSelectionLimits(0, 1)
                tip(sel, 'plane')
            dropdown(gc, 'axes')
            dropdown(gc, 'rot')
            check(gc, 'flip', s['flip'])
            dropdown(gc, 'anchor')
            dropdown(gc, 'align')
            _inp['dir_info'] = gc.addTextBoxCommandInput('dir_info', '', dir_text(), 1, True)
            # 波形ボタン: 1 つずつ独立したボタンにして、マウスを重ねたボタンの名前と説明を出す
            global _preset_key
            _preset_key = s['preset'] if s['preset'] in PRESET_KEYS else 'sine'
            ncol = 1 + max(len(keys) for _, keys in BUTTON_ROWS)
            table = gc.addTableCommandInput('preset_table', T('preset'), ncol,
                                            ':'.join(['5'] + ['2'] * (ncol - 1)))   # 左端は見出しの列 (狭い幅や長い訳語でも切れないように)
            table.minimumVisibleRows = len(BUTTON_ROWS)
            table.maximumVisibleRows = len(BUTTON_ROWS)
            try:
                table.tablePresentationStyle = adsk.core.TablePresentationStyles.transparentBackgroundTablePresentationStyle
            except Exception:
                pass
            table.tooltip = T('preset')
            table.tooltipDescription = T('tt_preset')
            _inp['preset_table'] = table
            for row, (label, keys) in enumerate(BUTTON_ROWS):
                head = table.commandInputs.addTextBoxCommandInput('hd_' + label, '', T(label), 1, True)
                table.addCommandInput(head, row, 0)
                for i, key in enumerate(keys):
                    b = table.commandInputs.addBoolValueInput('pb_' + key, preset_name(key), True,
                                                              _icon(key), key == _preset_key)
                    b.tooltip = preset_name(key)
                    b.tooltipDescription = T('wd_' + key)
                    table.addCommandInput(b, row, i + 1)
                    _inp['pb_' + key] = b
            _inp['wave_desc'] = gc.addTextBoxCommandInput('wave_desc', '', '', 5, True)
            run_button(gc, 'open_help', 'btn_open')

            # --- プレビュー (波形の欄のすぐ下)
            gc = group(c, 'grp_preview', T('grp_preview'))
            run_button(gc, 'preview_btn')
            _inp['pv_status'] = gc.addTextBoxCommandInput('pv_status', '', '', 2, True)
            check(gc, 'auto_preview', _store.get('auto_preview', False))
            w = gc.addDropDownCommandInput('pv_mode', T('pv_mode'), adsk.core.DropDownStyles.TextListDropDownStyle)
            for key in PVMODE_KEYS:
                w.listItems.add(T('pvm_' + key), key == pv_mode())
            tip(w, 'pv_mode')

            # --- 計算結果
            _inp['status'] = c.addTextBoxCommandInput('status', '', '', 4, True)

            # --- 寸法 (プリセット)
            gc = group(c, 'grp_wave', T('grp_wave'))
            dropdown(gc, 'amp_mode')
            value(gc, 'A', 'mm')
            value(gc, 'H', 'mm')
            dropdown(gc, 'period_mode')
            value(gc, 'period', 'mm')
            value(gc, 'freq', '')
            value(gc, 'cycles', '')
            value(gc, 'length', 'mm')
            value(gc, 'x0', 'mm')
            value(gc, 'offset', 'mm')
            dropdown(gc, 'phase_unit')
            value(gc, 'phase', 'deg')
            value(gc, 'phase_rad', 'rad', like='phase')
            value(gc, 'phase_frac', '', like='phase')
            value(gc, 'duty', '')
            value(gc, 'edge', '')
            value(gc, 'radius', 'mm')
            value(gc, 'decay', 'mm')
            tip(gc.addIntegerSpinnerCommandInput('ppp', T('ppp'), 4, 400, 2, int(s['ppp'])), 'ppp')
            run_button(gc, 'to_formula')

            # --- チャープ・変調波 (波形ごとの専用の欄。共通の寸法の欄の下)
            gc = group(c, 'grp_chirp', T('grp_chirp'))
            value(gc, 'chirp_p0', 'mm')
            value(gc, 'chirp_p1', 'mm')
            dropdown(gc, 'chirp_mode')
            gc = group(c, 'grp_mod', T('grp_mod'))
            dropdown(gc, 'mod_type')
            value(gc, 'mod_period', 'mm')
            value(gc, 'mod_depth', '')
            value(gc, 'mod_index', '')
            # 合成波: 方式と成分 1〜3 (成分 3 はふだん折りたたみ・オフ)
            gc = group(c, 'grp_combo', T('grp_combo'))
            dropdown(gc, 'combo_op')
            for j in range(1, COMBO_N + 1):
                gc = group(c, 'grp_cmp%d' % j, T('grp_cmp', j), expanded=(j != 3))
                if j == 3:
                    check(gc, 'combo_use3', s['combo_use3'])
                dropdown(gc, 'combo_w%d' % j)
                value(gc, 'combo_a%d' % j, 'mm')
                value(gc, 'combo_p%d' % j, 'mm')
                value(gc, 'combo_ph%d' % j, 'deg')

            # --- サイクロイド
            gc = group(c, 'grp_cyc', T('grp_cyc'))
            dropdown(gc, 'cyc_type')
            dropdown(gc, 'cyc_size')
            value(gc, 'cyc_r', 'mm')
            value(gc, 'cyc_d', 'mm')
            value(gc, 'cyc_R', 'mm')
            value(gc, 'cyc_k', '')
            value(gc, 'cyc_h', 'mm')
            value(gc, 'cyc_lam', 'mm')
            tip(gc.addIntegerSpinnerCommandInput('cyc_n', T('cyc_n'), 1, 500, 1, int(s['cyc_n'])), 'cyc_n')
            run_button(gc, 'cyc_formula')

            # --- インボリュート
            gc = group(c, 'grp_inv', T('grp_inv'))
            dropdown(gc, 'inv_mode')
            value(gc, 'inv_rb', 'mm')
            value(gc, 'inv_rend', 'mm')
            check(gc, 'inv_base', s['inv_base'])
            value(gc, 'inv_m', 'mm')
            tip(gc.addIntegerSpinnerCommandInput('inv_z', T('inv_z'), 6, 400, 1, int(s['inv_z'])), 'inv_z')
            value(gc, 'inv_alpha', 'deg')
            run_button(gc, 'inv_formula')

            # --- 螺旋
            gc = group(c, 'grp_spi', T('grp_spi'))
            dropdown(gc, 'spi_type')
            value(gc, 'spi_r0', 'mm')
            value(gc, 'spi_r1', 'mm')
            value(gc, 'spi_turns', '')
            value(gc, 'spi_height', 'mm')
            run_button(gc, 'spi_formula')
            # 立体化 (つる巻き線のときだけ。丸い線の断面をスイープしてばねにする)
            gc = group(c, 'grp_sweep', T('grp_sweep'))
            value(gc, 'sweep_d', 'mm')
            _inp['sweep_note'] = gc.addTextBoxCommandInput(
                'sweep_note', '', '<span style="color:#b60">{}</span>'.format(T('sweep_note')), 2, True)

            # --- クロソイド
            gc = group(c, 'grp_clo', T('grp_clo'))
            dropdown(gc, 'clo_mode')
            value(gc, 'clo_A', 'mm')
            value(gc, 'clo_L', 'mm')

            # --- スーパー楕円
            gc = group(c, 'grp_se', T('grp_se'))
            value(gc, 'se_w', 'mm')
            value(gc, 'se_h', 'mm')
            value(gc, 'se_n', '')
            run_button(gc, 'se_formula')

            # --- 定番曲線
            gc = group(c, 'grp_ck', T('grp_ck'))
            dropdown(gc, 'ck_kind')
            _inp['ck_desc'] = gc.addTextBoxCommandInput('ck_desc', '', '', 5, True)
            value(gc, 'ck_a', 'mm')
            value(gc, 'ck_b', 'mm')
            value(gc, 'ck_n', '')
            value(gc, 'ck_d', '')
            value(gc, 'ck_ph', 'deg')
            value(gc, 'ck_count', '')
            run_button(gc, 'ck_formula')

            # --- 工業曲線
            gc = group(c, 'grp_ik', T('grp_ik'))
            dropdown(gc, 'ik_kind')
            _inp['ik_desc'] = gc.addTextBoxCommandInput('ik_desc', '', '', 5, True)
            dropdown(gc, 'ik_law')
            dropdown(gc, 'ik_pat')
            dropdown(gc, 'ik_thr')
            dropdown(gc, 'ik_side')
            value(gc, 'ik_h', 'mm')
            value(gc, 'ik_L', 'mm')
            value(gc, 'ik_rise', '')
            value(gc, 'ik_dwell', '')
            value(gc, 'ik_count', '')
            value(gc, 'ik_m', 'mm')
            value(gc, 'ik_z', '')
            value(gc, 'ik_pa', 'deg')
            value(gc, 'ik_p', 'mm')
            value(gc, 'ik_n', '')
            value(gc, 'ik_t', 'mm')

            # --- 歯車の追加要素・立体化 (歯車の歯形のときだけ。立体化はスーパー楕円などの閉じた形でも使う)
            gc = group(c, 'grp_gear_aux', T('grp_gear_aux'))
            check(gc, 'gear_pitch', s['gear_pitch'])
            check(gc, 'gear_circles', s['gear_circles'])
            check(gc, 'gear_center', s['gear_center'])
            value(gc, 'gear_bore', 'mm')
            gc = group(c, 'grp_gear_ext', T('grp_gear_ext'))
            value(gc, 'gear_thick', 'mm')
            dropdown(gc, 'gear_dir')
            check(gc, 'gear_flip', s['gear_flip'])
            _inp['gear_ext_note'] = gc.addTextBoxCommandInput(
                'gear_ext_note', '', '<span style="color:#b60">{}</span>'.format(T('gear_ext_note')), 2, True)

            # --- カスタム式
            gc = group(c, 'grp_custom', T('grp_custom'))
            run_button(gc, 'back_params')
            dropdown(gc, 'custom_mode')
            w = dropdown(gc, 's3d_sample')
            # 項目ごとの説明は Fusion では出せないので、欄の説明に 6 種類の特徴の一覧を並べる
            w.tooltipDescription = T('tt_s3d_sample') + '<br>' + '<br>'.join(
                '・<b>{}</b>{}'.format(T('s3_' + k), T('s3l_' + k)) for k in SAMPLE3D)
            _inp['s3d_desc'] = gc.addTextBoxCommandInput('s3d_desc', '', '', 4, True)
            string(gc, 'expr_y', 'tt_expr_y', 'y =')
            string(gc, 'x_start', 'tt_x_range')
            string(gc, 'x_end', 'tt_x_range')
            string(gc, 'expr_px', 'tt_expr_param', 'x(t) =')
            string(gc, 'expr_py', 'tt_expr_param', 'y(t) =')
            string(gc, 'expr_pz', 'tt_expr_pz', 'z(t) =')
            # 式の入れ替えボタン (3D のとき。1 行に並べる)
            st_ = gc.addTableCommandInput('swap_table', T('swap3d'), len(SWAP3D), ':'.join(['1'] * len(SWAP3D)))
            st_.minimumVisibleRows = 1
            st_.maximumVisibleRows = 1
            try:
                st_.tablePresentationStyle = adsk.core.TablePresentationStyles.transparentBackgroundTablePresentationStyle
            except Exception:
                pass
            st_.tooltip = T('swap3d')
            st_.tooltipDescription = T('tt_swap3d')
            _inp['swap_table'] = st_
            for i, (bid, text, _o) in enumerate(SWAP3D):
                b = st_.commandInputs.addBoolValueInput(bid, text, False, '', False)
                try:
                    b.text = text
                except Exception:
                    pass
                b.tooltip = text
                b.tooltipDescription = T('tt_' + bid)
                st_.addCommandInput(b, 0, i)
                _inp[bid] = b
            string(gc, 'expr_r', 'tt_expr_r', 'r(t) =')
            string(gc, 't_start', 'tt_t_range')
            string(gc, 't_end', 'tt_t_range')
            tip(gc.addIntegerSpinnerCommandInput('count', T('count'), 2, 5000, 1, int(s['count'])), 'count')
            dropdown(gc, 'curve_type')
            check(gc, 'closed', s['closed'])
            string(gc, 'limit', 'tt_limit')
            # 3D 回転 (3D のときだけ。ふだんは折りたたむ)
            gr = group(c, 'grp_rot3d', T('grp_rot3d'), expanded=False)
            for k in ROT3D_KEYS:
                value(gr, k, 'deg')
            # ステップボタン (軸ごとに −/+。1 回で回す角度は設定タブ)
            rt = gr.addTableCommandInput('rot3_table', T('rot3_btns'), 3, '2:3:3')
            rt.minimumVisibleRows = 3
            rt.maximumVisibleRows = 3
            try:
                rt.tablePresentationStyle = adsk.core.TablePresentationStyles.transparentBackgroundTablePresentationStyle
            except Exception:
                pass
            rt.tooltip = T('rot3_btns')
            rt.tooltipDescription = T('tt_rot3_btns')
            _inp['rot3_table'] = rt
            for row, a in enumerate('xyz'):
                hd = rt.commandInputs.addTextBoxCommandInput('hd_r3_' + a, '', a.upper(), 1, True)
                rt.addCommandInput(hd, row, 0)
                for col, m in ((1, 'm'), (2, 'p')):
                    bid = 'r3_{}_{}'.format(a, m)
                    b = rt.commandInputs.addBoolValueInput(bid, bid, False, '', False)
                    b.tooltip = T('rot3_' + a)
                    b.tooltipDescription = T('tt_r3_' + m)
                    rt.addCommandInput(b, row, col)
                    _inp[bid] = b
            update_rot3d_btn_texts()
            gc = _inp['grp_custom'].children
            gc.addTextBoxCommandInput('help', '', T('help_html') + '<br>' + T('help_wave'), 5, True)
            _inp['formula_msg'] = c.addTextBoxCommandInput('formula_msg', '', '', 2, True)
            # エラー・注意 (寸法の欄の下。上の計算結果の欄が見えないときにも気づけるように)
            _inp['err_box'] = c.addTextBoxCommandInput('err_box', '', '', 2, True)
            _inp['err_box'].isVisible = False

            # --- 仕上げ
            gc = group(c, 'grp_out', T('grp_out'))
            check(gc, 'close_base', s['close_base'])
            value(gc, 'base_y', 'mm')

            # ================= タブ 2: 履歴・編集
            c = tab('tab_manage', T('tab_manage'))
            gc = group(c, 'grp_hist', T('grp_hist'))
            tip(gc.addDropDownCommandInput('history', T('history'),
                                           adsk.core.DropDownStyles.TextListDropDownStyle), 'history')
            tip(gc.addDropDownCommandInput('favorites', T('favorites'),
                                           adsk.core.DropDownStyles.TextListDropDownStyle), 'favorites')
            tip(gc.addStringValueInput('fav_name', T('fav_name'), ''), 'fav_name')
            wide_button(gc, 'fav_save')
            wide_button(gc, 'fav_delete')
            _inp['fav_msg'] = gc.addTextBoxCommandInput('fav_msg', '', '', 1, True)
            wide_button(gc, 'reset')

            gc = group(c, 'grp_edit', T('grp_edit'))
            es = gc.addSelectionInput('edit_target', T('edit_target'), T('edit_prompt'))
            es.addSelectionFilter('SketchCurves')
            es.addSelectionFilter('SolidBodies')      # スイープで作ったばねは、ボディを選んでも編集できる
            es.setSelectionLimits(0, 1)
            tip(es, 'edit_target')
            _inp['edit_info'] = gc.addTextBoxCommandInput('edit_info', '', '', 2, True)
            _inp['edit_msg'] = gc.addTextBoxCommandInput('edit_msg', '', '', 1, True)
            wide_button(gc, 'edit_cancel')

            # ================= タブ 3: 設定
            c = tab('tab_settings', T('tab_settings'))
            gc = group(c, 'grp_lang', T('grp_lang_only'))
            w = gc.addDropDownCommandInput('lang', T('lang'), adsk.core.DropDownStyles.TextListDropDownStyle)
            cur = _store.get('lang', 'auto')
            for code, native in LANGS:
                w.listItems.add(T('lang_auto') if code == 'auto' else native, code == cur)
            tip(w, 'lang')

            gc = group(c, 'grp_dialog', T('grp_dialog'))
            w = gc.addDropDownCommandInput('dlg_h', T('dlg_h'), adsk.core.DropDownStyles.TextListDropDownStyle)
            for key in DLG_MODES:
                w.listItems.add(T('dh_' + key), key == _dlg_mode())
            tip(w, 'dlg_h')
            w = gc.addIntegerSpinnerCommandInput('dlg_h_px', T('dlg_h_px'), DLG_H_MIN, DLG_H_MAX, 10,
                                                 _clamp(_store.get('dlg_h_px'), DLG_H_MIN, DLG_H_MAX, 700))
            tip(w, 'dlg_h_px').isVisible = _dlg_mode() == 'custom'
            w = gc.addDropDownCommandInput('dlg_w', T('dlg_w'), adsk.core.DropDownStyles.TextListDropDownStyle)
            curw = _store.get('dlg_w', 'normal')
            for key in DLG_WIDTH_KEYS:
                w.listItems.add(T('dw_' + key), key == curw)
            tip(w, 'dlg_w')
            w = gc.addIntegerSpinnerCommandInput('dlg_w_px', T('dlg_w_px'), DLG_W_MIN, DLG_W_MAX, 10,
                                                 _clamp(_store.get('dlg_w_px'), DLG_W_MIN, DLG_W_MAX, 500))
            tip(w, 'dlg_w_px').isVisible = curw == 'custom'

            gc = group(c, 'grp_ops', T('grp_ops'))
            w = gc.addIntegerSpinnerCommandInput('rot3_step', T('rot3_step'), ROT3D_STEP_MIN, ROT3D_STEP_MAX, 1,
                                                 rot3d_step())
            tip(w, 'rot3_step')
            check(gc, 'show_tips', tips_on())

            gc = group(c, 'grp_about', T('grp_about'))
            gc.addTextBoxCommandInput('about', '', about_html(), 11, True)
            run_button(gc, 'open_help_s', 'btn_open')
            ob = run_button(gc, 'open_license', 'btn_open')
            ob.isVisible = os.path.exists(LICENSE_PATH)
            ob = run_button(gc, 'open_notice', 'btn_open')
            ob.isVisible = os.path.exists(NOTICE_PATH)
            gc.addTextBoxCommandInput('lic_hint', '', '<span style="color:#888">{}</span>'.format(T('lic_hint')), 4, True)

            gc = group(c, 'grp_disclaimer', T('grp_disclaimer'))
            gc.addTextBoxCommandInput('disclaimer', '', T('disclaimer'), 8, True)

            refresh_lists(_store)
            update_visibility()
            sync_all()
            global _fav_auto
            _fav_auto = True
            update_fav_name()
            if not tips_on():
                try:
                    strip_tooltips(ins)
                    log('tooltips hidden (setting)')
                except Exception:
                    log_exc('strip tooltips')   # 説明を消せなくても、ダイアログはそのまま使えるようにする

            for ev, h in [(cmd.execute, ExecuteHandler()),
                          (cmd.executePreview, PreviewHandler()),
                          (cmd.validateInputs, ValidateHandler()),
                          (cmd.inputChanged, InputChangedHandler()),
                          (cmd.preSelect, PreSelectHandler()),
                          (cmd.destroy, DestroyHandler())]:
                ev.add(h)
                _handlers.append(h)
            update_toggle_texts()
            apply_dialog_size(True)
        except Exception:
            _ui.messageBox('{}:\n{}'.format(T('err_generic'), traceback.format_exc()), T('cmd_name'))


# ================================================================ バージョン・ライセンス情報

def about_info():
    info = {'version': '', 'author': '', 'license': '', 'copyright': '', 'url': '',
            'created': '', 'updated': '', 'coding': ''}
    try:
        with open(MANIFEST_PATH, 'r', encoding='utf-8') as f:
            m = json.load(f)
        info['version'] = m.get('version', '')
        info['author'] = m.get('author', '')
    except Exception:
        pass
    try:
        with open(ABOUT_PATH, 'r', encoding='utf-8') as f:
            a = json.load(f)
        for k in ('author', 'license', 'copyright', 'url', 'created', 'updated', 'coding'):
            if a.get(k):
                info[k] = a[k]
    except Exception:
        pass
    return info


def about_html():
    i = about_info()

    def row(label, val):
        return '<b>{}</b>: {}'.format(T(label), val if val else T('about_unset'))
    url = i['url']
    if url:
        url = '<a href="{0}">{0}</a>'.format(url)
    lines = ['<b>{}</b>'.format(T('cmd_name')),
             row('about_version', i['version']),
             row('about_author', i['author']),
             row('about_design', i['author']),
             row('about_coding', T('coding_value', i['coding']) if i['coding'] else ''),
             row('about_created', i['created']),
             row('about_updated', i['updated']),
             row('about_license', i['license']),
             row('about_copyright', i['copyright']),
             row('about_url', url)]
    if not os.path.exists(LICENSE_PATH):
        lines.append('<span style="color:#888">{}</span>'.format(T('lic_missing')))
    return '<br>'.join(lines)


def help_path():
    """開くヘルプのファイル。言語別 → 共通 → README.md の順に探す。"""
    for name in ('index_{}.html'.format(_lang), 'index.html'):
        f = os.path.join(HELP_DIR, name)
        if os.path.exists(f):
            return f, True
    f = os.path.join(ADDIN_DIR, 'README.md')
    return (f, False) if os.path.exists(f) else (None, False)


def open_help():
    """ヘルプを既定のブラウザで開く。HTML のヘルプなら、選んでいる波形の節 (#プリセットキー) へ飛ぶ。
    Windows ではローカルのファイルを開くときに # 以降が捨てられることがあるので、
    help/_open.html (その場で作る中継のページ) を開き、そこから目的の節へ移る。"""
    f, is_html = help_path()
    if not f:
        _ui.messageBox(T('help_missing'))
        return
    import webbrowser
    target = f
    if is_html:
        anchor = _preset_key or 'top'
        name = os.path.basename(f)
        try:
            jump = os.path.join(HELP_DIR, '_open.html')
            with open(jump, 'w', encoding='utf-8') as fp:
                fp.write('<!DOCTYPE html><html><head><meta charset="utf-8">'
                         '<meta http-equiv="refresh" content="0; url={0}#{1}">'
                         '<title>FunctionCurve Help</title></head><body>'
                         '<a href="{0}#{1}">FunctionCurve Help</a></body></html>'.format(name, anchor))
            target = jump
        except Exception:
            log_exc('help jump page')          # 中継のページを作れなければ、ヘルプを直接開く (節には飛ばない)
    url = 'file:///' + target.replace('\\', '/').lstrip('/')
    webbrowser.open(url)
    log('open help: ' + url)


def open_text(path):
    if os.path.exists(path):
        import webbrowser
        webbrowser.open('file:///' + path.replace('\\', '/').lstrip('/'))


def open_license():
    open_text(LICENSE_PATH)


def open_notice():
    open_text(NOTICE_PATH)


# ================================================================ 起動/終了

def _update_command_texts():
    cmd_def = _ui.commandDefinitions.itemById(CMD_ID)
    if not cmd_def:
        return
    for attr, val in (('name', T('cmd_name')), ('tooltip', T('cmd_desc'))):
        try:
            setattr(cmd_def, attr, val)
        except Exception:
            pass


def run(context):
    global _app, _ui, _store
    try:
        _app = adsk.core.Application.get()
        _ui = _app.userInterface
        _store = _load_store()
        apply_lang(_store)

        cmd_def = _ui.commandDefinitions.itemById(CMD_ID)
        if cmd_def:
            cmd_def.deleteMe()
        cmd_def = _ui.commandDefinitions.addButtonDefinition(CMD_ID, T('cmd_name'), T('cmd_desc'), RES_DIR)
        h = CreatedHandler()
        cmd_def.commandCreated.add(h)
        _handlers.append(h)

        try:
            _app.unregisterCustomEvent(EVT_REOPEN)
        except Exception:
            pass
        evt = _app.registerCustomEvent(EVT_REOPEN)
        rh = ReopenHandler()
        evt.add(rh)
        _handlers.append(rh)
        try:
            _app.unregisterCustomEvent(EVT_CG)
        except Exception:
            pass
        evt = _app.registerCustomEvent(EVT_CG)
        ch = CgHandler()
        evt.add(ch)
        _handlers.append(ch)
        try:
            _app.unregisterCustomEvent(EVT_SIZE)
        except Exception:
            pass
        evt = _app.registerCustomEvent(EVT_SIZE)
        sh = SizeHandler()
        evt.add(sh)
        _handlers.append(sh)
        log('add-in started (version {})'.format(about_info().get('version')))

        ws = _ui.workspaces.itemById(WORKSPACE_ID)
        for pid in PANEL_IDS:
            panel = ws.toolbarPanels.itemById(pid) if ws else None
            if not panel:
                continue
            ctrl = panel.controls.itemById(CMD_ID)
            if ctrl:
                ctrl.deleteMe()
            panel.controls.addCommand(cmd_def)
    except Exception:
        if _ui:
            _ui.messageBox('{}:\n{}'.format(T('err_startup'), traceback.format_exc()), T('cmd_name'))


def stop(context):
    try:
        for evt_id in (EVT_REOPEN, EVT_CG, EVT_SIZE):
            try:
                _app.unregisterCustomEvent(evt_id)
            except Exception:
                pass
        ws = _ui.workspaces.itemById(WORKSPACE_ID)
        for pid in PANEL_IDS:
            panel = ws.toolbarPanels.itemById(pid) if ws else None
            if panel:
                ctrl = panel.controls.itemById(CMD_ID)
                if ctrl:
                    ctrl.deleteMe()
        cmd_def = _ui.commandDefinitions.itemById(CMD_ID)
        if cmd_def:
            cmd_def.deleteMe()
        _handlers.clear()
    except Exception:
        if _ui:
            _ui.messageBox('{}:\n{}'.format(T('err_stop'), traceback.format_exc()), T('cmd_name'))
