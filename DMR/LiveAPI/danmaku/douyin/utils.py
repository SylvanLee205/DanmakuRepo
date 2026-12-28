import os
import hashlib
import threading

_WEBMSSDK_LOCK = threading.Lock()
_WEBMSSDK_CACHE: dict[str, str] = {}


class DouyinDanmakuUtils:
    @staticmethod
    def load_webmssdk(js_file: str):
        dir_path = os.path.dirname(os.path.realpath(__file__))
        js_path = os.path.join(dir_path, js_file)
        with _WEBMSSDK_LOCK:
            cached = _WEBMSSDK_CACHE.get(js_path)
            if cached is not None:
                return cached
        with open(js_path, 'r', encoding='utf-8') as f:
            content = f.read()
        with _WEBMSSDK_LOCK:
            _WEBMSSDK_CACHE[js_path] = content
        return content

    @staticmethod
    def get_user_unique_id() -> str:
        import random
        return str(random.randint(7300000000000000000, 7999999999999999999))

    @staticmethod
    def get_x_ms_stub(params: dict) -> str:
        sig_params = ','.join([f'{k}={v}' for k, v in params.items()])
        return hashlib.md5(sig_params.encode()).hexdigest()

    @staticmethod
    def get_signature(x_ms_stub: str):
        from DMR.LiveAPI.douyin import douyin_utils
        import jsengine
        ctx = jsengine.jsengine()
        user_agent = douyin_utils.base_headers.get('user-agent', '')
        js_dom = f"""
document = {{}}
window = {{}}
navigator = {{
'userAgent': '{user_agent}'
}}
""".strip()
        js_enc = DouyinDanmakuUtils.load_webmssdk('webmssdk.js')
        final_js = js_dom + js_enc
        ctx.eval(final_js)
        function_caller = f"get_sign('{x_ms_stub}')"
        signature = ctx.eval(function_caller)
        # print("signature: ", signature)
        return signature
