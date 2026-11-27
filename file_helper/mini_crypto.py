"""Small OpenSSL bindings for the existing TLS, ECDSA and AES-GCM protocols."""

import base64
import ctypes
from pathlib import Path
import secrets
import ssl
import sys


def _load_crypto():
    roots = [
        Path(sys.executable).resolve().parent,
        Path(sys.executable).resolve().parent / "DLLs",
        Path(sys.executable).resolve().parent / "_internal",
        Path(sys.base_prefix) / "DLLs",
    ]
    candidates = []
    for root in roots:
        candidates.extend(sorted(root.glob("libcrypto*.dll")))
    names = [str(path) for path in dict.fromkeys(candidates)]
    names.extend(["libcrypto-3-x64.dll", "libcrypto-3.dll", "libcrypto.so.3", "libcrypto.dylib"])
    for name in names:
        try:
            return ctypes.CDLL(name)
        except OSError:
            pass
    raise ImportError("无法加载 Python 自带的 OpenSSL")


LIBCRYPTO = _load_crypto()
P = ctypes.c_void_p
I = ctypes.c_int
L = ctypes.c_long
C = ctypes.c_char_p
Z = ctypes.c_size_t


def _bind(name, args, result=I):
    function = getattr(LIBCRYPTO, name)
    function.argtypes = args
    function.restype = result
    return function


_BIO_s_mem = _bind("BIO_s_mem", [], P)
_BIO_new = _bind("BIO_new", [P], P)
_BIO_free = _bind("BIO_free", [P])
_BIO_write = _bind("BIO_write", [P, C, I])
_BIO_read = _bind("BIO_read", [P, P, I])
_BIO_ctrl = _bind("BIO_ctrl", [P, I, L, P], L)
_EVP_PKEY_free = _bind("EVP_PKEY_free", [P])
_EVP_PKEY_up_ref = _bind("EVP_PKEY_up_ref", [P])
_EVP_PKEY_Q_keygen = getattr(LIBCRYPTO, "EVP_PKEY_Q_keygen", None)
if _EVP_PKEY_Q_keygen:
    _EVP_PKEY_Q_keygen.restype = P
_EVP_PKEY_CTX_new_id = _bind("EVP_PKEY_CTX_new_id", [I, P], P)
_EVP_PKEY_CTX_free = _bind("EVP_PKEY_CTX_free", [P])
_EVP_PKEY_keygen_init = _bind("EVP_PKEY_keygen_init", [P])
_EVP_PKEY_CTX_set_ec_paramgen_curve_nid = _bind("EVP_PKEY_CTX_set_ec_paramgen_curve_nid", [P, I])
_EVP_PKEY_keygen = _bind("EVP_PKEY_keygen", [P, P])
_EVP_MD_CTX_new = _bind("EVP_MD_CTX_new", [], P)
_EVP_MD_CTX_free = _bind("EVP_MD_CTX_free", [P])
_EVP_sha256 = _bind("EVP_sha256", [], P)
_EVP_DigestSignInit = _bind("EVP_DigestSignInit", [P, P, P, P, P])
_EVP_DigestSign = _bind("EVP_DigestSign", [P, P, P, C, Z])
_EVP_DigestVerifyInit = _bind("EVP_DigestVerifyInit", [P, P, P, P, P])
_EVP_DigestVerify = _bind("EVP_DigestVerify", [P, C, Z, C, Z])
_PEM_read_bio_PrivateKey = _bind("PEM_read_bio_PrivateKey", [P, P, P, P], P)
_PEM_write_bio_PrivateKey = _bind("PEM_write_bio_PrivateKey", [P, P, P, P, I, P, P])
_i2d_PrivateKey = _bind("i2d_PrivateKey", [P, P])
_i2d_PUBKEY = _bind("i2d_PUBKEY", [P, P])
_d2i_PUBKEY = _bind("d2i_PUBKEY", [P, P, L], P)
_X509_new = _bind("X509_new", [], P)
_X509_free = _bind("X509_free", [P])
_X509_set_version = _bind("X509_set_version", [P, L])
_X509_get_serialNumber = _bind("X509_get_serialNumber", [P], P)
_ASN1_INTEGER_set = _bind("ASN1_INTEGER_set", [P, L])
_X509_get0_notBefore = _bind("X509_get0_notBefore", [P], P)
_X509_get0_notAfter = _bind("X509_get0_notAfter", [P], P)
_X509_gmtime_adj = _bind("X509_gmtime_adj", [P, L], P)
_X509_get_subject_name = _bind("X509_get_subject_name", [P], P)
_X509_set_issuer_name = _bind("X509_set_issuer_name", [P, P])
_X509_NAME_add_entry_by_txt = _bind("X509_NAME_add_entry_by_txt", [P, C, I, C, I, I, I])
_X509_set_pubkey = _bind("X509_set_pubkey", [P, P])
_X509_sign = _bind("X509_sign", [P, P, P])
_i2d_X509 = _bind("i2d_X509", [P, P])
_d2i_X509 = _bind("d2i_X509", [P, P, L], P)
_X509_get_pubkey = _bind("X509_get_pubkey", [P], P)
_EVP_CIPHER_CTX_new = _bind("EVP_CIPHER_CTX_new", [], P)
_EVP_CIPHER_CTX_free = _bind("EVP_CIPHER_CTX_free", [P])
_EVP_aes_128_gcm = _bind("EVP_aes_128_gcm", [], P)
_EVP_aes_192_gcm = _bind("EVP_aes_192_gcm", [], P)
_EVP_aes_256_gcm = _bind("EVP_aes_256_gcm", [], P)
_EVP_EncryptInit_ex = _bind("EVP_EncryptInit_ex", [P, P, P, C, C])
_EVP_EncryptUpdate = _bind("EVP_EncryptUpdate", [P, P, P, C, I])
_EVP_EncryptFinal_ex = _bind("EVP_EncryptFinal_ex", [P, P, P])
_EVP_DecryptInit_ex = _bind("EVP_DecryptInit_ex", [P, P, P, C, C])
_EVP_DecryptUpdate = _bind("EVP_DecryptUpdate", [P, P, P, C, I])
_EVP_DecryptFinal_ex = _bind("EVP_DecryptFinal_ex", [P, P, P])
_EVP_CIPHER_CTX_ctrl = _bind("EVP_CIPHER_CTX_ctrl", [P, I, I, P])


class InvalidSignature(ValueError):
    pass


def _check(result):
    if result != 1:
        raise ValueError("OpenSSL 操作失败")


def _der(function, pointer):
    size = function(pointer, None)
    if size <= 0:
        raise ValueError("OpenSSL 编码失败")
    output = ctypes.create_string_buffer(size)
    cursor = ctypes.c_void_p(ctypes.addressof(output))
    if function(pointer, ctypes.byref(cursor)) != size:
        raise ValueError("OpenSSL 编码失败")
    return output.raw


def _read_bio(function, pointer):
    bio = _BIO_new(_BIO_s_mem())
    if not bio:
        raise MemoryError("无法创建 OpenSSL BIO")
    try:
        _check(function(bio, pointer))
        size = _BIO_ctrl(bio, 10, 0, None)
        output = ctypes.create_string_buffer(max(1, size))
        if size and _BIO_read(bio, output, size) != size:
            raise ValueError("OpenSSL 编码失败")
        return output.raw[:size]
    finally:
        _BIO_free(bio)


def _parse_der(function, data):
    cursor = ctypes.c_char_p(data)
    pointer = function(None, ctypes.byref(cursor), len(data))
    if not pointer:
        raise ValueError("密钥或证书格式无效")
    return pointer


def pem_block(data, label):
    encoded = base64.b64encode(data).decode("ascii")
    lines = "\n".join(encoded[index:index + 64] for index in range(0, len(encoded), 64))
    return f"-----BEGIN {label}-----\n{lines}\n-----END {label}-----\n".encode("ascii")


class PublicKey:
    def __init__(self, pointer):
        self._pointer = pointer

    def __del__(self):
        if getattr(self, "_pointer", None):
            _EVP_PKEY_free(self._pointer)

    def public_bytes(self):
        return _der(_i2d_PUBKEY, self._pointer)

    def verify(self, signature, data):
        context = _EVP_MD_CTX_new()
        if not context:
            raise MemoryError("无法创建 OpenSSL 上下文")
        try:
            _check(_EVP_DigestVerifyInit(context, None, _EVP_sha256(), None, self._pointer))
            result = _EVP_DigestVerify(context, signature, len(signature), data, len(data))
            if result == 0:
                raise InvalidSignature("设备签名无效")
            _check(result)
        finally:
            _EVP_MD_CTX_free(context)


class PrivateKey:
    def __init__(self, pointer):
        self._pointer = pointer

    def __del__(self):
        if getattr(self, "_pointer", None):
            _EVP_PKEY_free(self._pointer)

    def public_key(self):
        _check(_EVP_PKEY_up_ref(self._pointer))
        return PublicKey(self._pointer)

    def private_bytes(self):
        return _der(_i2d_PrivateKey, self._pointer)

    def private_pem(self):
        return _read_bio(lambda bio, pointer: _PEM_write_bio_PrivateKey(
            bio, pointer, None, None, 0, None, None
        ), self._pointer)

    def self_signed(self, common_name, days):
        return _self_signed_certificate(self._pointer, common_name, days)

    def sign(self, data):
        context = _EVP_MD_CTX_new()
        if not context:
            raise MemoryError("无法创建 OpenSSL 上下文")
        try:
            _check(_EVP_DigestSignInit(context, None, _EVP_sha256(), None, self._pointer))
            size = Z()
            _check(_EVP_DigestSign(context, None, ctypes.byref(size), data, len(data)))
            output = ctypes.create_string_buffer(size.value)
            _check(_EVP_DigestSign(context, output, ctypes.byref(size), data, len(data)))
            return output.raw[:size.value]
        finally:
            _EVP_MD_CTX_free(context)


def generate_private_key():
    if _EVP_PKEY_Q_keygen:
        pointer = _EVP_PKEY_Q_keygen(None, None, b"EC", b"P-256")
        if not pointer:
            raise ValueError("无法生成设备身份")
        return PrivateKey(pointer)
    context = _EVP_PKEY_CTX_new_id(408, None)
    if not context:
        raise MemoryError("无法创建 OpenSSL 上下文")
    try:
        _check(_EVP_PKEY_keygen_init(context))
        _check(_EVP_PKEY_CTX_set_ec_paramgen_curve_nid(context, 415))
        pointer = P()
        _check(_EVP_PKEY_keygen(context, ctypes.byref(pointer)))
        return PrivateKey(pointer)
    finally:
        _EVP_PKEY_CTX_free(context)


def load_pem_private_key(data):
    bio = _BIO_new(_BIO_s_mem())
    if not bio:
        raise MemoryError("无法创建 OpenSSL BIO")
    try:
        if _BIO_write(bio, data, len(data)) != len(data):
            raise ValueError("无法读取设备身份")
        pointer = _PEM_read_bio_PrivateKey(bio, None, None, None)
        if not pointer:
            raise ValueError("设备身份私钥无效")
        return PrivateKey(pointer)
    finally:
        _BIO_free(bio)


def load_der_public_key(data):
    p256_prefix = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d03010703420004")
    if len(data) != 91 or not data.startswith(p256_prefix):
        raise ValueError("未知设备身份")
    return PublicKey(_parse_der(_d2i_PUBKEY, data))


def _self_signed_certificate(pointer, common_name, days):
    certificate = _X509_new()
    if not certificate:
        raise MemoryError("无法创建证书")
    try:
        _check(_X509_set_version(certificate, 2))
        _check(_ASN1_INTEGER_set(_X509_get_serialNumber(certificate), secrets.randbits(31) or 1))
        if not _X509_gmtime_adj(_X509_get0_notBefore(certificate), -86400):
            raise ValueError("无法设置证书有效期")
        if not _X509_gmtime_adj(_X509_get0_notAfter(certificate), days * 86400):
            raise ValueError("无法设置证书有效期")
        name = _X509_get_subject_name(certificate)
        encoded_name = common_name.encode("utf-8")
        _check(_X509_NAME_add_entry_by_txt(name, b"CN", 0x1001, encoded_name, len(encoded_name), -1, 0))
        _check(_X509_set_issuer_name(certificate, name))
        _check(_X509_set_pubkey(certificate, pointer))
        if _X509_sign(certificate, pointer, _EVP_sha256()) <= 0:
            raise ValueError("无法签署设备证书")
        return _der(_i2d_X509, certificate)
    finally:
        _X509_free(certificate)


def self_signed_certificate(key, common_name, days):
    return key.self_signed(common_name, days)


def certificate_public_key(data):
    certificate = _parse_der(_d2i_X509, data)
    try:
        pointer = _X509_get_pubkey(certificate)
        if not pointer:
            raise ValueError("设备证书无效")
        return PublicKey(pointer)
    finally:
        _X509_free(certificate)


class AESGCM:
    def __init__(self, key):
        if len(key) not in (16, 24, 32):
            raise ValueError("AES 密钥长度无效")
        self._key = key
        self._cipher = {16: _EVP_aes_128_gcm, 24: _EVP_aes_192_gcm, 32: _EVP_aes_256_gcm}[len(key)]()

    def encrypt(self, nonce, data, associated_data):
        if len(nonce) != 12:
            raise ValueError("AES-GCM nonce 长度无效")
        context = _EVP_CIPHER_CTX_new()
        if not context:
            raise MemoryError("无法创建 OpenSSL 上下文")
        try:
            _check(_EVP_EncryptInit_ex(context, self._cipher, None, None, None))
            _check(_EVP_CIPHER_CTX_ctrl(context, 9, len(nonce), None))
            _check(_EVP_EncryptInit_ex(context, None, None, self._key, nonce))
            length = I()
            if associated_data:
                _check(_EVP_EncryptUpdate(context, None, ctypes.byref(length), associated_data, len(associated_data)))
            output = ctypes.create_string_buffer(max(1, len(data) + 16))
            _check(_EVP_EncryptUpdate(context, output, ctypes.byref(length), data, len(data)))
            total = length.value
            _check(_EVP_EncryptFinal_ex(context, ctypes.byref(output, total), ctypes.byref(length)))
            total += length.value
            tag = ctypes.create_string_buffer(16)
            _check(_EVP_CIPHER_CTX_ctrl(context, 0x10, 16, tag))
            return output.raw[:total] + tag.raw
        finally:
            _EVP_CIPHER_CTX_free(context)

    def decrypt(self, nonce, data, associated_data):
        if len(nonce) != 12 or len(data) < 16:
            raise ValueError("AES-GCM 数据无效")
        ciphertext, tag = data[:-16], data[-16:]
        context = _EVP_CIPHER_CTX_new()
        if not context:
            raise MemoryError("无法创建 OpenSSL 上下文")
        try:
            _check(_EVP_DecryptInit_ex(context, self._cipher, None, None, None))
            _check(_EVP_CIPHER_CTX_ctrl(context, 9, len(nonce), None))
            _check(_EVP_DecryptInit_ex(context, None, None, self._key, nonce))
            length = I()
            if associated_data:
                _check(_EVP_DecryptUpdate(context, None, ctypes.byref(length), associated_data, len(associated_data)))
            output = ctypes.create_string_buffer(max(1, len(ciphertext)))
            _check(_EVP_DecryptUpdate(context, output, ctypes.byref(length), ciphertext, len(ciphertext)))
            total = length.value
            tag_buffer = ctypes.create_string_buffer(tag, 16)
            _check(_EVP_CIPHER_CTX_ctrl(context, 0x11, 16, tag_buffer))
            if _EVP_DecryptFinal_ex(context, ctypes.byref(output, total), ctypes.byref(length)) != 1:
                raise ValueError("AES-GCM 校验失败")
            return output.raw[:total + length.value]
        finally:
            _EVP_CIPHER_CTX_free(context)
