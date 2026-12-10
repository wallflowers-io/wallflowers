//! oidc — Log in with WallFlowers: an identity client's id_token (OpenID Connect Core 1.0,
//! the authorization code flow with PKCE).
//!
//! The window signs the person in as for any client; an identity client's code carries who
//! signed in (token.rs `Who`), and /oidc/token trades it, server to server, for a compact JWS
//! signed EdDSA (RFC 8037) that the site checks against /.well-known/jwks.json. The client
//! reaches nothing: no token, and no session once the code is spent.
//!
//! `sub` is PAIRWISE (Ralph, 9 Dec 2026): HMAC-SHA256 under the sub key, of the client id and
//! the account's key, so two sites cannot match their members and none learns the key the
//! auth service serves a wrap and head under. Losing the sub key changes every `sub`.

use base64::engine::general_purpose::URL_SAFE_NO_PAD as B64;
use base64::Engine;
use ed25519_dalek::{Signer, SigningKey};
use sha2::{Digest, Sha256};
use std::io::{self, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;
use zeroize::Zeroizing;

/// How long an id_token is good for: the site checks it at once, on the exchange.
pub const ID_TOKEN_SECS: u64 = 300;

/// The keys an id_token needs, and the issuer it names.
pub struct Oidc {
    issuer: String,
    signing: SigningKey,
    kid: String,
    sub_key: Zeroizing<[u8; 32]>,
}

/// 32 bytes of base64url from a key file, or why not.
fn read_key(path: &str) -> Result<Zeroizing<[u8; 32]>, String> {
    let text = Zeroizing::new(std::fs::read_to_string(path).map_err(|e| format!("{path}: {e}"))?);
    let bytes = Zeroizing::new(B64.decode(text.trim()).map_err(|_| format!("{path}: not base64url"))?);
    let key: [u8; 32] = bytes.as_slice().try_into().map_err(|_| format!("{path}: not 32 bytes"))?;
    Ok(Zeroizing::new(key))
}

/// `door oidc-keygen <path>`: 32 random bytes as base64url, to <path>, 0400, never over a
/// file already there. Answers the key id it would have as a signing key.
pub fn keygen(path: &Path) -> io::Result<String> {
    let mut key = Zeroizing::new([0u8; 32]);
    rand_core::RngCore::fill_bytes(&mut rand_core::OsRng, key.as_mut());
    let text = Zeroizing::new(format!("{}\n", B64.encode(key.as_ref())));
    let mut f = std::fs::OpenOptions::new().write(true).create_new(true).mode(0o400).open(path).map_err(|e| {
        if e.kind() == io::ErrorKind::AlreadyExists {
            io::Error::new(e.kind(), format!("{} exists; refusing to replace a key", path.display()))
        } else {
            e
        }
    })?;
    f.write_all(text.as_bytes())?;
    f.sync_all()?;
    Ok(kid_of(&SigningKey::from_bytes(&key)))
}

/// A key's id: the first 16 hex of the SHA-256 of its public half.
fn kid_of(k: &SigningKey) -> String {
    hex::encode(&Sha256::digest(k.verifying_key().as_bytes())[..8])
}

impl Oidc {
    /// From `DOOR_OIDC_KEY` and `DOOR_OIDC_SUB_KEY`: both, or neither (None); one alone, or
    /// a key that will not read, is refused.
    pub fn from_env(issuer: &str) -> Result<Option<Self>, String> {
        let get = |n: &str| std::env::var(n).ok().filter(|s| !s.is_empty());
        match (get("DOOR_OIDC_KEY"), get("DOOR_OIDC_SUB_KEY")) {
            (None, None) => Ok(None),
            (Some(k), Some(s)) => Ok(Some(Self::new(issuer, &*read_key(&k)?, read_key(&s)?))),
            _ => Err("DOOR_OIDC_KEY and DOOR_OIDC_SUB_KEY are set together or not at all".into()),
        }
    }

    pub fn new(issuer: &str, signing: &[u8; 32], sub_key: Zeroizing<[u8; 32]>) -> Self {
        let signing = SigningKey::from_bytes(signing);
        Self { issuer: issuer.trim_end_matches('/').to_string(), kid: kid_of(&signing), signing, sub_key }
    }

    /// The member's id at `client`: stable for that client, and unlinkable across clients.
    pub fn sub(&self, client: &str, pk: &str) -> String {
        let mut msg = client.as_bytes().to_vec();
        msg.push(0);
        msg.extend_from_slice(&hex::decode(pk).unwrap_or_else(|_| pk.as_bytes().to_vec()));
        B64.encode(crate::pow::hmac(&self.sub_key, &msg))
    }

    /// The id_token for `client`: who signed in, as of `now` (seconds since the epoch). No
    /// `name` where the account has none yet.
    pub fn id_token(&self, client: &str, pk: &str, name: &str, nonce: &str, now: u64) -> String {
        let header = serde_json::json!({ "alg": "EdDSA", "kid": self.kid, "typ": "JWT" });
        let mut claims = serde_json::json!({
            "iss": self.issuer,
            "sub": self.sub(client, pk),
            "aud": client,
            "nonce": nonce,
            "iat": now,
            "exp": now + ID_TOKEN_SECS,
        });
        if !name.is_empty() {
            claims["name"] = name.into();
        }
        let input = format!("{}.{}", B64.encode(header.to_string()), B64.encode(claims.to_string()));
        let sig = self.signing.sign(input.as_bytes());
        format!("{input}.{}", B64.encode(sig.to_bytes()))
    }

    /// The JWK Set the sites check an id_token against (RFC 8037 §2).
    pub fn jwks(&self) -> serde_json::Value {
        serde_json::json!({ "keys": [{
            "kty": "OKP", "crv": "Ed25519", "use": "sig", "alg": "EdDSA", "kid": self.kid,
            "x": B64.encode(self.signing.verifying_key().as_bytes()),
        }] })
    }

    /// OpenID Connect Discovery 1.0 §3: what a site reads to find the rest.
    pub fn discovery(&self) -> serde_json::Value {
        let at = |p: &str| format!("{}{p}", self.issuer);
        serde_json::json!({
            "issuer": self.issuer,
            "authorization_endpoint": at("/oidc/authorize"),
            "token_endpoint": at("/oidc/token"),
            "jwks_uri": at("/.well-known/jwks.json"),
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "subject_types_supported": ["pairwise"],
            "id_token_signing_alg_values_supported": ["EdDSA"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": ["openid"],
            "claims_supported": ["iss", "sub", "aud", "nonce", "iat", "exp", "name"],
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use ed25519_dalek::{Signature, Verifier, VerifyingKey};

    fn oidc(sub_key: u8) -> Oidc {
        Oidc::new("https://secure.wallflowers.io/", &[1u8; 32], Zeroizing::new([sub_key; 32]))
    }

    const PK: &str = "aa00000000000000000000000000000000000000000000000000000000000001";

    /// The id_token verifies with the key the JWKS publishes, under the kid its header names,
    /// and says what the site checks: issuer, audience, nonce, a five-minute life, the name.
    #[test]
    fn the_id_token_verifies_against_the_jwks() {
        let o = oidc(9);
        let t = o.id_token("ourcanals", PK, "Ada", "n-1", 1_000);
        let [h, c, s] = t.split('.').collect::<Vec<_>>()[..] else { panic!("three parts") };
        let header: serde_json::Value = serde_json::from_slice(&B64.decode(h).unwrap()).unwrap();
        let claims: serde_json::Value = serde_json::from_slice(&B64.decode(c).unwrap()).unwrap();
        let jwk = &o.jwks()["keys"][0];
        assert_eq!((header["alg"].as_str(), header["kid"].as_str()), (Some("EdDSA"), jwk["kid"].as_str()));
        assert_eq!((jwk["kty"].as_str(), jwk["crv"].as_str()), (Some("OKP"), Some("Ed25519")));
        let x: [u8; 32] = B64.decode(jwk["x"].as_str().unwrap()).unwrap().try_into().unwrap();
        let sig = Signature::from_slice(&B64.decode(s).unwrap()).unwrap();
        VerifyingKey::from_bytes(&x).unwrap().verify(format!("{h}.{c}").as_bytes(), &sig).expect("verifies");
        assert_eq!(claims["iss"], "https://secure.wallflowers.io", "the issuer has no trailing slash");
        assert_eq!((claims["aud"].as_str(), claims["nonce"].as_str(), claims["name"].as_str()), (Some("ourcanals"), Some("n-1"), Some("Ada")));
        assert_eq!(claims["exp"].as_u64().unwrap() - claims["iat"].as_u64().unwrap(), ID_TOKEN_SECS);
        assert_eq!(claims["sub"].as_str().unwrap().len(), 43);
        assert!(o.id_token("ourcanals", PK, "", "n-1", 1_000).split('.').nth(1).is_some_and(|c| {
            serde_json::from_slice::<serde_json::Value>(&B64.decode(c).unwrap()).unwrap().get("name").is_none()
        }), "no name: no claim");
    }

    /// Pairwise: one person's sub is the same at one site every time, different at another,
    /// and different under another sub key; the account's key is not in it.
    #[test]
    fn the_sub_is_pairwise() {
        let o = oidc(9);
        assert_eq!(o.sub("ourcanals", PK), o.sub("ourcanals", PK));
        assert_ne!(o.sub("ourcanals", PK), o.sub("othersite", PK));
        assert_ne!(o.sub("ourcanals", PK), oidc(8).sub("ourcanals", PK));
        assert!(!o.sub("ourcanals", PK).contains(PK));
    }

    /// Discovery names this issuer's endpoints, and only what it does: the code flow, S256,
    /// EdDSA, pairwise subjects, a public client.
    #[test]
    fn discovery_names_the_endpoints_and_nothing_more() {
        let d = oidc(9).discovery();
        assert_eq!(d["token_endpoint"], "https://secure.wallflowers.io/oidc/token");
        assert_eq!(d["jwks_uri"], "https://secure.wallflowers.io/.well-known/jwks.json");
        assert_eq!(d["authorization_endpoint"], "https://secure.wallflowers.io/oidc/authorize");
        assert_eq!(d["subject_types_supported"], serde_json::json!(["pairwise"]));
        assert_eq!(d["token_endpoint_auth_methods_supported"], serde_json::json!(["none"]));
    }

    /// A key file is written once, 0400, and reads back to the kid keygen answered.
    #[test]
    fn keygen_writes_once_and_reads_back() {
        let path = std::env::temp_dir().join(format!("door-oidc-key-{}", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let kid = keygen(&path).unwrap();
        assert!(keygen(&path).is_err(), "never over a key already there");
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(std::fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o400);
        let k = read_key(path.to_str().unwrap()).unwrap();
        assert_eq!(kid_of(&SigningKey::from_bytes(&k)), kid);
        let _ = std::fs::remove_file(&path);
    }
}
