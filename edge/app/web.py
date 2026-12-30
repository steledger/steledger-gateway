"""Server-rendered HTML for the *dynamic* parts of the web-login flow.

Static pages (index, login) live in ``site/`` and are served by Caddy + cached by
Cloudflare. Only these two pages are rendered here because they carry per-session
data (the JWT) and must not be cached. They link the shared static ``/style.css``.
"""
from __future__ import annotations

import html


def _shell(inner: str, *, err: bool = False) -> str:
    cls = "card err" if err else "card"
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="robots" content="noindex">'
        "<title>Steledger</title>"
        '<link rel="stylesheet" href="/style.css"></head><body>'
        f'<div class="{cls}"><div class="brand">'
        f'<img src="/logo.svg" alt="" width="26" height="26"><span>Steledger</span></div>'
        f"{inner}</div></body></html>"
    )


def _human_ttl(seconds: int) -> str:
    if seconds >= 86400:
        d = seconds // 86400
        return f"{d} day{'s' if d != 1 else ''}"
    if seconds >= 3600:
        h = seconds // 3600
        return f"{h} hour{'s' if h != 1 else ''}"
    return f"{max(1, seconds // 60)} min"


def result_page(github_login: str, token: str, ttl_seconds: int, tariff: str) -> str:
    login = html.escape(github_login)
    tok = html.escape(token)
    inner = (
        '<div class="accent"></div>'
        f'<div class="badge">✓ Signed in as @{login}</div>'
        '<div class="tokbox"><label>Session token (Bearer)</label>'
        f'<textarea class="tok" id="tok" readonly>{tok}</textarea>'
        '<button class="copy" onclick="navigator.clipboard.writeText('
        "document.getElementById('tok').value).then(()=>{this.textContent='Copied ✓'})"
        '">Copy token</button></div>'
        f'<div class="meta">Expires in {_human_ttl(ttl_seconds)} · {html.escape(tariff)} tier</div>'
        '<a class="back" href="/login">← back</a>'
    )
    return _shell(inner)


def error_page(message: str) -> str:
    inner = (
        "<h1>Sign-in failed</h1>"
        f'<p class="sub">{html.escape(message)}</p>'
        '<a class="back" href="/login">← try again</a>'
    )
    return _shell(inner, err=True)


# --- the MCP sign-in chooser (oauth_provider.authorize, key sign-in enabled) ---
# Plain forms that work without JavaScript; a small script only adds a button
# for an EVM browser wallet when one is present.

_GITHUB_ICON = (
    '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 '
    "6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-"
    ".48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-"
    ".52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 "
    "0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1"
    ".16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07"
    '-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0016 8c0-4.42-3.58-8-8-8z"/></svg>'
)

_HEX_OF = (
    "const hex=s=>'0x'+Array.from(new TextEncoder().encode(s))"
    ".map(b=>b.toString(16).padStart(2,'0')).join('');"
)


def _problem(error: str | None) -> str:
    return f'<p class="problem" role="alert">{html.escape(error)}</p>' if error else ""


def signin_page(state: str, github_url: str, account: str = "", error: str | None = None) -> str:
    st = html.escape(state)
    inner = (
        '<div class="accent"></div>'
        "<h1>Sign in</h1>"
        '<p class="sub">Your MCP client is connecting to Steledger. Choose how to sign in: '
        "your records will be named after that account.</p>"
        f"{_problem(error)}"
        f'<a class="btn" href="{html.escape(github_url)}">{_GITHUB_ICON} Continue with GitHub</a>'
        '<div class="or">or sign with a key you hold</div>'
        '<form class="keyform" method="post" action="/auth/signin/key" id="kf">'
        f'<input type="hidden" name="state" value="{st}">'
        '<label for="acct">Emercoin (E… or em1q…) or EVM (0x…) address</label>'
        f'<input id="acct" name="account" required autocomplete="off" spellcheck="false" '
        f'value="{html.escape(account)}">'
        '<button class="btn ghost" type="submit">Sign with this key</button>'
        "</form>"
        '<button class="btn ghost" id="wallet" type="button" hidden>Use a browser wallet (EVM)</button>'
        '<p class="note">Signing proves you hold the key. It sends no transaction and costs nothing. '
        "Key accounts write under lower limits than GitHub accounts.</p>"
        "<script>"
        "if(window.ethereum){const b=document.getElementById('wallet');b.hidden=false;"
        "b.onclick=async()=>{try{const a=await ethereum.request({method:'eth_requestAccounts'});"
        "document.getElementById('acct').value=a[0];document.getElementById('kf').submit()}"
        "catch(e){b.textContent='Wallet: '+(e.message||e)}}}"
        "</script>"
    )
    return _shell(inner)


def key_sign_page(
    state: str, account: str, address: str, family: str, message: str, error: str | None = None
) -> str:
    if family == "evm":
        how = ("Sign the text below with your wallet (personal_sign), or use the button if "
               "the wallet is in this browser. Paste the signature (0x…) here.")
    else:
        how = ("In Emercoin Core: File → Sign message, choose this address, paste the text "
               "exactly as shown, and press Sign. Paste the signature here. From a terminal: "
               "<code>emercoin-cli signmessage ADDRESS \"TEXT\"</code>.")
    inner = (
        '<div class="accent"></div>'
        "<h1>Sign with your key</h1>"
        f'<p class="sub">{how}</p>'
        f"{_problem(error)}"
        '<div class="tokbox"><label for="msg">Text to sign — valid for five minutes</label>'
        f'<textarea class="tok msg" id="msg" readonly>{html.escape(message)}</textarea>'
        '<button class="copy" type="button" onclick="navigator.clipboard.writeText('
        "document.getElementById('msg').value).then(()=>{this.textContent='Copied ✓'})"
        '">Copy text</button></div>'
        '<form class="keyform" method="post" action="/auth/signin/key/verify" id="sf">'
        f'<input type="hidden" name="state" value="{html.escape(state)}">'
        f'<input type="hidden" name="account" value="{html.escape(account)}">'
        '<label for="sig">Signature</label>'
        '<textarea class="tok" id="sig" name="signature" required spellcheck="false"></textarea>'
        '<button class="btn" type="submit">Sign in</button>'
        "</form>"
    )
    if family == "evm":
        inner += (
            f'<button class="btn ghost" id="wallet" type="button" data-address="{html.escape(address)}" '
            "hidden>Sign with the browser wallet</button>"
            "<script>"
            f"{_HEX_OF}"
            "if(window.ethereum){const b=document.getElementById('wallet');b.hidden=false;"
            "b.onclick=async()=>{try{const s=await ethereum.request({method:'personal_sign',"
            "params:[hex(document.getElementById('msg').value),b.dataset.address]});"
            "document.getElementById('sig').value=s;document.getElementById('sf').submit()}"
            "catch(e){b.textContent='Wallet: '+(e.message||e)}}}"
            "</script>"
        )
    inner += f'<a class="back" href="/auth/signin?state={html.escape(state)}">← choose again</a>'
    return _shell(inner)
