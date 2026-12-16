# Test JWKS fixtures (test-only)

No key material is committed here. `tests/gateway/test_access_jwt.py` generates two RSA-2048
keys in memory when the module runs. They exist only inside that test process, are never used
outside it, and sign tokens that the fake JWKS fetch then verifies through the production
`parse_jwks`. The tests make no network calls.
