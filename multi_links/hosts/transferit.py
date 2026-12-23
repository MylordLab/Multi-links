"""Resolvedor para Transfer.it (https://transfer.it/t/<handle>) — serviço do MEGA.

Fluxo em modo somente texto (nunca inicia downloads):
1. Extrai o identificador da transferência (`/t/<handle>`).
2. Consulta metadados via API pública do Transfer.it/MEGA (`POST https://bt7.api.mega.co.nz/cs`):
   - `{"a": "xi", "xh": "<handle>"}`: título, contagem e tamanho total.
   - `{"a": "f", "c": 1, "r": 1}` (com `x=<handle>`): árvore de nós (arquivos e pastas).
3. Decifra localmente (AES-128-CBC em Python puro/stdlib, sem `pip`) o atributo `a` de cada
   arquivo para obter o nome real e ordenar corretamente (`part01`, `part02`, ...).
4. Solicita em lote (`{"a": "g", "g": 1, "ssl": 2, "n": "<nodeHandle>"}`) a URL assinada
   **individual** de cada arquivo (NÃO usa o pacote ZIP "Fazer o download de tudo").
5. Calcula `key_hex` e `iv_hex` (AES-128-CTR) de cada arquivo.
   IMPORTANTE: a CDN do Transfer.it/MEGA (`gfs*.userstorage.mega.co.nz/dl/...`) entrega
   exclusivamente bytes criptografados em AES-128-CTR — IDM/navegador direto baixa arquivo
   ilegível. Use os botões do banner (`Copiar curl+openssl` / `Copiar chaves JSON`) ou
   abra a página original no navegador.
"""

from __future__ import annotations

import base64
import json
import re
import struct
import threading
import urllib.parse
from datetime import datetime, timezone
from typing import Any

from multi_links.hosts.base import BaseHostResolver, HttpSession, ResolveCancelled
from multi_links.models import (
    AppSettings,
    ConversionResult,
    ConversionStatus,
    FileInfo,
    HostMeta,
)

TRANSFERIT_DOMAIN = "transfer.it"
API_ENDPOINTS = (
    "https://bt7.api.mega.co.nz/cs",
    "https://g.api.mega.co.nz/cs",
)
TRANSFER_PATH_RE = re.compile(r"^/t/([A-Za-z0-9_-]{6,32})/?$")
CTRL_CHARS_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]"
)

# ----------------------------------------------------------------------
# AES-128 puro (FIPS-197) apenas para decifrar metadados `a` (~64-256 B)
# ----------------------------------------------------------------------
_SBOX = (
    0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
    0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
    0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
    0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
    0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
    0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
    0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
    0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
    0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
    0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
    0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
    0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
    0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
    0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
    0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
    0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16,
)
_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _gmul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return p


def _aes128_expand_key(key: bytes) -> list[list[int]]:
    w = [list(key[i : i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = list(w[i - 1])
        if i % 4 == 0:
            temp = [_SBOX[temp[(j + 1) % 4]] for j in range(4)]
            temp[0] ^= _RCON[i // 4 - 1]
        w.append([w[i - 4][j] ^ temp[j] for j in range(4)])
    return w


def _aes128_decrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    s = list(block)

    def add_round_key(r: int) -> None:
        rk = round_keys[r * 4 : r * 4 + 4]
        for c in range(4):
            for row in range(4):
                s[c * 4 + row] ^= rk[c][row]

    add_round_key(10)
    for r in range(9, -1, -1):
        # InvShiftRows (column-major state)
        s = [
            s[0], s[13], s[10], s[7],
            s[4], s[1], s[14], s[11],
            s[8], s[5], s[2], s[15],
            s[12], s[9], s[6], s[3],
        ]
        # InvSubBytes
        s = [_INV_SBOX[b] for b in s]
        add_round_key(r)
        if r > 0:
            # InvMixColumns
            for c in range(4):
                a0, a1, a2, a3 = s[c * 4 : c * 4 + 4]
                s[c * 4] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
                s[c * 4 + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
                s[c * 4 + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
                s[c * 4 + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
    return bytes(s)


def aes128_cbc_decrypt_zero_iv(data: bytes, key: bytes) -> bytes:
    """Decifra AES-128-CBC com IV zero (esquema de atributos do MEGA/Transfer.it)."""
    if len(key) != 16 or not data or len(data) % 16 != 0:
        return b""
    rk = _aes128_expand_key(key)
    prev = b"\x00" * 16
    out = bytearray()
    for off in range(0, len(data), 16):
        blk = data[off : off + 16]
        dec = _aes128_decrypt_block(blk, rk)
        out.extend(a ^ b for a, b in zip(dec, prev))
        prev = blk
    return bytes(out)


def _b64url_decode(raw: str) -> bytes:
    cleaned = (raw or "").strip()
    return base64.urlsafe_b64decode(cleaned + "=" * (-len(cleaned) % 4))


def unwrap_node_key(k_b64: str, is_folder: bool = False) -> tuple[bytes, str]:
    """Deriva chave AES-128 e IV hexadecimal a partir do campo `k` do nó MEGA."""
    raw = _b64url_decode(k_b64)
    if is_folder or len(raw) == 16:
        if len(raw) != 16:
            return b"", ""
        return raw, "00" * 16
    if len(raw) < 32:
        return b"", ""
    u = struct.unpack(">8I", raw[:32])
    aes_key = struct.pack(">4I", u[0] ^ u[4], u[1] ^ u[5], u[2] ^ u[6], u[3] ^ u[7])
    iv_ctr = struct.pack(">2I", u[4], u[5]) + b"\x00" * 8
    return aes_key, iv_ctr.hex()


def decrypt_node_name(a_b64: str, aes_key: bytes) -> str:
    """Decifra o nome real (`n`) do atributo `MEGA{...}` de um nó."""
    if not a_b64 or not aes_key:
        return ""
    try:
        ct = _b64url_decode(a_b64)
        plain = aes128_cbc_decrypt_zero_iv(ct, aes_key).rstrip(b"\x00")
        if not plain.startswith(b"MEGA{"):
            return ""
        obj = json.loads(plain[4:].decode("utf-8", errors="replace"))
        if isinstance(obj, dict):
            return _clean_text(str(obj.get("n") or ""))
    except Exception:
        return ""
    return ""


def _clean_text(value: str, limit: int = 260) -> str:
    cleaned = CTRL_CHARS_RE.sub(" ", value or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:limit]


def _is_transferit_domain(netloc: str) -> bool:
    host = netloc.split(":", 1)[0].lower()
    return host == TRANSFERIT_DOMAIN or host.endswith("." + TRANSFERIT_DOMAIN)


def _is_safe_mega_cdn_url(candidate: str | None) -> str | None:
    if not candidate:
        return None
    raw = candidate.strip()
    if not raw or CTRL_CHARS_RE.search(raw) or any(ch.isspace() for ch in raw):
        return None
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    host = (parsed.hostname or "").lower()
    if not (host.endswith(".mega.co.nz") or host.endswith(".mega.nz")):
        return None
    if parsed.scheme.lower() == "http":
        raw = "https://" + raw[len("http://") :]
    return raw


def _format_utc_ts(ts: Any) -> str:
    try:
        val = int(ts)
        if val <= 0:
            return ""
        return datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


def parse_transferit_url(url: str) -> tuple[str, str]:
    """Retorna `('transfer', handle)` para `https://transfer.it/t/<handle>` ou `('unknown', '')`."""
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except ValueError:
        return "unknown", ""
    if not _is_transferit_domain(parsed.netloc):
        return "unknown", ""
    m = TRANSFER_PATH_RE.match(parsed.path or "")
    if m:
        return "transfer", m.group(1)
    return "unknown", ""


class TransferItResolver(BaseHostResolver):
    meta = HostMeta(
        host_id="transferit",
        name="Transfer.it",
        domains=("transfer.it",),
        implemented=True,
        supports_folders=True,
        supports_metadata=True,
        description=(
            "Lista e resolve cada arquivo individual de transferências públicas do Transfer.it "
            "(/t/<handle>, plataforma MEGA), ignorando o ZIP 'Fazer o download de tudo'."
        ),
        examples=("https://transfer.it/t/<handle>",),
        notes=(
            "A CDN do Transfer.it/MEGA entrega bytes criptografados em AES-128-CTR (IDM direto "
            "baixa arquivo ilegível). Use o botão 'Copiar curl+openssl' ou 'Copiar chaves JSON' "
            "no banner que aparece no Conversor, ou abra a página original no navegador."
        ),
    )

    def matches(self, url: str) -> bool:
        try:
            parsed = urllib.parse.urlparse(url.strip())
        except ValueError:
            return False
        return _is_transferit_domain(parsed.netloc)

    def _api_call(
        self,
        session: HttpSession,
        commands: list[dict[str, Any]],
        xh: str | None = None,
        seq: int = 0,
        cancel_event: threading.Event | None = None,
    ) -> tuple[list[Any] | None, int | None, str]:
        """Executa chamada JSON no backend MEGA do Transfer.it com fallback de endpoint."""
        qs = f"?id={seq}&v=3" + (f"&x={urllib.parse.quote(xh)}" if xh else "")
        body = json.dumps(commands).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://transfer.it",
            "Referer": f"https://transfer.it/t/{xh}" if xh else "https://transfer.it/",
        }
        last_err = ""
        for base in API_ENDPOINTS:
            try:
                resp = session.request(
                    base + qs,
                    method="POST",
                    data=body,
                    headers=headers,
                    cancel_event=cancel_event,
                    follow_redirects=True,
                )
            except ResolveCancelled:
                raise
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                continue

            if resp.status == 429:
                return None, -3, "HTTP 429"
            try:
                parsed = json.loads(resp.text())
            except ValueError:
                last_err = f"Resposta inválida (HTTP {resp.status})"
                continue
            if isinstance(parsed, int):
                return None, parsed, f"MEGA errno {parsed}"
            if isinstance(parsed, list):
                return parsed, None, ""
            last_err = f"Formato inesperado (HTTP {resp.status})"
        return None, None, last_err or "Falha ao contatar API do Transfer.it."

    def _map_mega_error(self, input_url: str, code: int | None, detail: str) -> list[ConversionResult]:
        if code in (-9, -2):
            return [
                ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.NOT_FOUND,
                    message="Transferência não encontrada, expirada ou removida do Transfer.it.",
                )
            ]
        if code in (-14, -11):
            return [
                ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.PASSWORD_REQUIRED,
                    message=(
                        "Transferência protegida por senha no Transfer.it. "
                        "Abra a página original no navegador para digitar a senha."
                    ),
                )
            ]
        if code in (-3, -18):
            return [
                ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.RATE_LIMITED,
                    retry_after=30,
                    message="Transfer.it/MEGA pediu para aguardar (EAGAIN/429). Tente em ~30s.",
                )
            ]
        if code == -16:
            return [
                ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.BLOCKED,
                    message="Transferência bloqueada pelo Transfer.it/MEGA.",
                )
            ]
        return [
            ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.ERROR,
                message=f"Erro da API do Transfer.it: {_clean_text(detail, 140)}.",
            )
        ]

    def resolve(
        self,
        url: str,
        settings: AppSettings,
        cancel_event: threading.Event | None = None,
    ) -> list[ConversionResult]:
        kind, xh = parse_transferit_url(url)
        if kind != "transfer":
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.INVALID_URL,
                    message="Formato inválido. Use https://transfer.it/t/<handle>.",
                )
            ]

        session = HttpSession(settings)

        # 1) Metadados da transferência (título, contagem, detecção de senha)
        xi_res, xi_err, xi_msg = self._api_call(
            session, [{"a": "xi", "xh": xh}], xh=None, seq=0, cancel_event=cancel_event
        )
        if xi_res is None:
            return self._map_mega_error(url, xi_err, xi_msg)

        xi_item = xi_res[0] if xi_res else None
        if isinstance(xi_item, int):
            return self._map_mega_error(url, xi_item, f"MEGA errno {xi_item}")
        if isinstance(xi_item, dict) and xi_item.get("p"):
            return self._map_mega_error(url, -14, "password required")

        # 2) Lista completa de nós (arquivos individuais — ignora handle ZIP `z`)
        f_res, f_err, f_msg = self._api_call(
            session, [{"a": "f", "c": 1, "r": 1}], xh=xh, seq=1, cancel_event=cancel_event
        )
        if f_res is None:
            return self._map_mega_error(url, f_err, f_msg)

        f_item = f_res[0] if f_res else None
        if isinstance(f_item, int):
            return self._map_mega_error(url, f_item, f"MEGA errno {f_item}")
        nodes = f_item.get("f") if isinstance(f_item, dict) else None
        if not isinstance(nodes, list):
            return self._map_mega_error(url, None, "Lista de arquivos ausente na resposta.")

        # Monta nomes de arquivos e pastas (decifra `a` em AES-128-CBC puro)
        file_entries: list[dict[str, Any]] = []
        for node in nodes:
            if not isinstance(node, dict) or node.get("t") != 0:
                continue
            nh = str(node.get("h") or "").strip()
            k_b64 = str(node.get("k") or "").strip()
            a_b64 = str(node.get("a") or "").strip()
            if not nh:
                continue
            aes_key, iv_hex = unwrap_node_key(k_b64, is_folder=False)
            fname = decrypt_node_name(a_b64, aes_key) or f"{nh}.bin"
            raw_size = node.get("s")
            try:
                size_bytes = int(raw_size) if raw_size is not None else None
            except (TypeError, ValueError):
                size_bytes = None
            file_entries.append(
                {
                    "h": nh,
                    "name": fname,
                    "size": size_bytes,
                    "created": _format_utc_ts(node.get("ts")),
                    "key_hex": aes_key.hex() if aes_key else "",
                    "iv_hex": iv_hex,
                }
            )

        if not file_entries:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.NOT_FOUND,
                    message="Nenhum arquivo individual encontrado nesta transferência.",
                )
            ]

        # Respeita configuração "Pastas públicas" para transferências com múltiplos arquivos
        if len(file_entries) > 1 and not settings.expand_folders:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ERROR,
                    message=(
                        f"Esta transferência contém {len(file_entries)} arquivos individuais. "
                        "Marque 'Pastas públicas' para extrair todos os links."
                    ),
                )
            ]

        # Ordena por nome para manter part01 .. part23 em ordem
        file_entries.sort(key=lambda e: e["name"].lower())

        # 3) Solicita URLs individuais assinadas em lotes (evita o ZIP "download all")
        g_map: dict[str, dict[str, Any] | int] = {}
        chunk_size = 50
        for start in range(0, len(file_entries), chunk_size):
            chunk = file_entries[start : start + chunk_size]
            cmds = [{"a": "g", "g": 1, "ssl": 2, "n": e["h"]} for e in chunk]
            g_res, g_err, g_msg = self._api_call(
                session, cmds, xh=xh, seq=2 + start, cancel_event=cancel_event
            )
            if g_res is None:
                return self._map_mega_error(url, g_err, g_msg)
            for entry, g_item in zip(chunk, g_res):
                g_map[entry["h"]] = g_item

        results: list[ConversionResult] = []
        for entry in file_entries:
            nh = entry["h"]
            fname = entry["name"]
            size_bytes = entry["size"]
            g_item = g_map.get(nh)
            fi = FileInfo(
                quickkey=nh,
                filename=fname,
                size_bytes=size_bytes,
                created=entry["created"],
                normal_url=url,
            )

            if isinstance(g_item, int):
                results.append(
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.RATE_LIMITED if g_item in (-3, -18) else ConversionStatus.ERROR,
                        filename=fname,
                        size_bytes=size_bytes,
                        source_folder=url,
                        file_info=fi,
                        retry_after=30 if g_item in (-3, -18) else None,
                        message=f"Transfer.it retornou código {g_item} para este arquivo.",
                    )
                )
                continue

            dl_url = _is_safe_mega_cdn_url(g_item.get("g") if isinstance(g_item, dict) else None)
            if not dl_url:
                results.append(
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.ERROR,
                        filename=fname,
                        size_bytes=size_bytes,
                        source_folder=url,
                        file_info=fi,
                        message="API não retornou URL de download válida para este arquivo.",
                    )
                )
                continue

            crypto = None
            if entry["key_hex"] and entry["iv_hex"]:
                crypto = {
                    "cipher": "AES-128-CTR",
                    "key_hex": entry["key_hex"],
                    "iv_hex": entry["iv_hex"],
                }

            results.append(
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.SUCCESS,
                    direct_url=dl_url,
                    filename=fname,
                    size_bytes=size_bytes,
                    method="api (bt7 MEGA + individual)",
                    source_folder=url,
                    file_info=fi,
                    crypto_info=crypto,
                    message=(
                        "Arquivo individual (CDN criptografada em AES-128-CTR — "
                        "IDM direto baixa arquivo ilegível; use 'Copiar curl+openssl' ou o navegador)."
                    ),
                )
            )

        return results
