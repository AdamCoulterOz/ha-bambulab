# SPDX-License-Identifier: MIT
"""OpenSSL 3 EVP PKCS#1 v1.5 private operation without a digest.

The caller validates trust, key type and identity before invoking this helper.
No private material is written to disk, logged, or passed to a subprocess.
"""

from __future__ import annotations

import ctypes
import ctypes.util

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


class NativeRsaError(ValueError):
    """A secret-free error from the native proof provider."""


def _provider():
    try:
        path = ctypes.util.find_library("crypto")
        if not path:
            raise NativeRsaError("native_provider_unavailable")
        lib = ctypes.CDLL(path)
        lib.OpenSSL_version_num.argtypes = []
        lib.OpenSSL_version_num.restype = ctypes.c_ulong
        if lib.OpenSSL_version_num() >> 28 != 3:
            raise NativeRsaError("native_provider_unsupported")
        definitions = {
            "BIO_new_mem_buf": ([ctypes.c_void_p, ctypes.c_int], ctypes.c_void_p),
            "BIO_free": ([ctypes.c_void_p], ctypes.c_int),
            "PEM_read_bio_PrivateKey": (
                [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p],
                ctypes.c_void_p,
            ),
            "EVP_PKEY_free": ([ctypes.c_void_p], None),
            "EVP_PKEY_CTX_new": ([ctypes.c_void_p, ctypes.c_void_p], ctypes.c_void_p),
            "EVP_PKEY_CTX_free": ([ctypes.c_void_p], None),
            "EVP_PKEY_sign_init": ([ctypes.c_void_p], ctypes.c_int),
            "EVP_PKEY_CTX_set_rsa_padding": (
                [ctypes.c_void_p, ctypes.c_int],
                ctypes.c_int,
            ),
            "EVP_PKEY_sign": (
                [
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_size_t),
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                ],
                ctypes.c_int,
            ),
        }
        for name, (arguments, result) in definitions.items():
            function = getattr(lib, name)
            function.argtypes, function.restype = arguments, result
        return lib
    except OSError, AttributeError, TypeError:
        raise NativeRsaError("native_provider_unavailable") from None


def raw_pkcs1_sign(key, message: bytes, *, _lib=None) -> bytes:
    """Sign raw bytes with OpenSSL EVP, then verify via the public operation."""
    if (
        not isinstance(key, rsa.RSAPrivateKey)
        or not isinstance(message, bytes)
        or not 1 <= len(message) <= 128
    ):
        raise NativeRsaError("native_signing_input_invalid")
    lib = _provider() if _lib is None else _lib
    pem = bytearray(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    pem_buffer = (ctypes.c_ubyte * len(pem)).from_buffer(pem)
    data = ctypes.create_string_buffer(message)
    bio = private = context = None
    try:
        bio = lib.BIO_new_mem_buf(pem_buffer, len(pem))
        if not bio:
            raise NativeRsaError("native_signing_failed")
        private = lib.PEM_read_bio_PrivateKey(bio, None, None, None)
        if not private:
            raise NativeRsaError("native_signing_failed")
        context = lib.EVP_PKEY_CTX_new(private, None)
        if (
            not context
            or lib.EVP_PKEY_sign_init(context) <= 0
            or lib.EVP_PKEY_CTX_set_rsa_padding(context, 1) <= 0
        ):
            raise NativeRsaError("native_signing_failed")
        length = ctypes.c_size_t()
        if (
            lib.EVP_PKEY_sign(context, None, ctypes.byref(length), data, len(message))
            <= 0
            or length.value != (key.key_size + 7) // 8
        ):
            raise NativeRsaError("native_signing_failed")
        result = (ctypes.c_ubyte * length.value)()
        if (
            lib.EVP_PKEY_sign(context, result, ctypes.byref(length), data, len(message))
            <= 0
        ):
            raise NativeRsaError("native_signing_failed")
        signature = bytes(result[: length.value])
        public = key.public_key().public_numbers()
        check = pow(int.from_bytes(signature, "big"), public.e, public.n).to_bytes(
            (key.key_size + 7) // 8, "big"
        )
        expected = (
            b"\x00\x01" + b"\xff" * (len(check) - len(message) - 3) + b"\x00" + message
        )
        if check != expected:
            raise NativeRsaError("native_signing_failed")
        return signature
    finally:
        if context:
            lib.EVP_PKEY_CTX_free(context)
        if private:
            lib.EVP_PKEY_free(private)
        if bio:
            lib.BIO_free(bio)
        for i in range(len(pem)):
            pem[i] = 0
