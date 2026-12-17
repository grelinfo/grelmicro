//! Compiled hot paths for grelmicro.
//!
//! Only work that earns the crossing lives here. A call into Rust costs 55
//! nanoseconds measured, so anything doing less than about a microsecond of
//! real work belongs in Python, which is where the token cache and the ban
//! table stayed after being measured both ways.
//!
//! What is here today is JWT verification, where a signature check is some
//! twelve microseconds and the crossing is rounding error. The Python layer
//! owns configuration, error taxonomy, framework wiring and the reader that
//! builds the claims. This crate owns key selection, the header and
//! signature checks, a read of the payload that refuses what is not one JSON
//! object, and the registered claim checks on the claims the reader built,
//! all in one call across the boundary.
//!
//! Verification releases the GIL for the work that touches no Python object.
//!
//! Signing is here too, for the assertion a client authenticates with. It
//! runs once per token fetch, so speed is not the reason: one crypto library
//! in the process is. `Signer` signs bytes and nothing more. The header, the
//! claims and the encoding stay in Python, which owns the rules they follow.

use std::collections::{HashMap, HashSet};

use aws_lc_rs::digest;
use aws_lc_rs::rand::SystemRandom;
use aws_lc_rs::signature::{
    self, EcdsaKeyPair, EcdsaSigningAlgorithm, Ed25519KeyPair, RsaEncoding, RsaKeyPair,
};
use jsonwebtoken::errors::ErrorKind;
use jsonwebtoken::jwk::Jwk;
use jsonwebtoken::{
    decode, decode_header, get_current_timestamp, Algorithm, DecodingKey, Validation,
};
use pyo3::create_exception;
use pyo3::exceptions::{PyException, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString};
use std::fmt;

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use serde::de::{Deserialize, Deserializer, MapAccess, SeqAccess, Visitor};
use serde_json::Value;

create_exception!(
    grelmicro_core,
    CoreVerificationError,
    PyException,
    "Raised when a token fails verification, carrying (reason, detail, subject)."
);

/// One key as the Python layer hands it over: `(kid, algorithm, material, format)`.
///
/// `format` is `pem` for PEM or a raw `HS*` secret, and `jwk` for a single JWK
/// serialised as JSON. A JWKS is passed as one entry per key it holds.
type KeySpec = Vec<(Option<String>, String, Vec<u8>, String)>;

/// Map a `jsonwebtoken` failure to the stable tag the Python layer branches on.
fn reason_of(error: &jsonwebtoken::errors::Error) -> &'static str {
    match error.kind() {
        ErrorKind::InvalidToken | ErrorKind::Base64(_) | ErrorKind::Json(_) => "malformed",
        ErrorKind::InvalidSignature => "signature",
        ErrorKind::ExpiredSignature => "expired",
        ErrorKind::ImmatureSignature => "not-yet-valid",
        ErrorKind::InvalidAudience => "audience",
        ErrorKind::InvalidIssuer => "issuer",
        ErrorKind::InvalidAlgorithm | ErrorKind::InvalidAlgorithmName => "algorithm",
        ErrorKind::MissingRequiredClaim(_) => "missing-claim",
        _ => "invalid",
    }
}

/// Build the exception the Python layer converts into `TokenRejectedError`.
///
/// The token itself is never part of the message: it is a live credential and
/// the message reaches logs.
fn rejected(reason: &str, detail: String) -> PyErr {
    CoreVerificationError::new_err((reason.to_string(), detail, None::<String>))
}

/// Build the exception for a token whose signature verified.
///
/// Carries the token's `sub`, which can be trusted once the signature checked
/// out, so a refusal still names the caller it refused.
fn refused(kind: ErrorKind, subject: Option<&str>) -> PyErr {
    let error = jsonwebtoken::errors::Error::from(kind);
    refused_with(reason_of(&error), &error.to_string(), subject)
}

/// Build the exception for a token whose signature verified, by reason.
fn refused_with(reason: &str, detail: &str, subject: Option<&str>) -> PyErr {
    CoreVerificationError::new_err((
        reason.to_string(),
        detail.to_string(),
        subject.map(str::to_string),
    ))
}

/// How a registered claim reads, in the three states `jsonwebtoken` tells apart.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Parsed<T> {
    /// The claim holds a value of the expected shape.
    Value(T),
    /// The claim holds a value of another shape, `null` included where noted.
    Failed,
    /// The claim is absent.
    Absent,
}

/// Read a `NumericDate` the way `jsonwebtoken` 11 reads `exp` and `nbf`.
///
/// A non-negative integer up to `u64::MAX` is taken as is, and a finite
/// non-negative float below `u64::MAX` is rounded. Anything else, `null` and
/// `true` included, fails.
fn numeric(claim: Option<&Bound<'_, PyAny>>) -> Parsed<u64> {
    let Some(value) = claim else {
        return Parsed::Absent;
    };
    if value.is_instance_of::<PyBool>() {
        return Parsed::Failed;
    }
    if let Ok(integer) = value.cast::<PyInt>() {
        return integer
            .extract::<u64>()
            .map_or(Parsed::Failed, Parsed::Value);
    }
    let Ok(float) = value.cast::<PyFloat>() else {
        return Parsed::Failed;
    };
    match float.value() {
        #[allow(
            clippy::cast_precision_loss,
            clippy::cast_possible_truncation,
            clippy::cast_sign_loss
        )]
        float if float.is_finite() && float >= 0.0 && float < u64::MAX as f64 => {
            Parsed::Value(float.round() as u64)
        }
        _ => Parsed::Failed,
    }
}

/// Read `sub` the way `jsonwebtoken` 11 reads it, where `null` is absent.
fn text<'a, 'py>(claim: Option<&'a Bound<'py, PyAny>>) -> Parsed<&'a Bound<'py, PyString>> {
    match claim {
        None => Parsed::Absent,
        Some(value) if value.is_none() => Parsed::Absent,
        Some(value) => value
            .cast::<PyString>()
            .map_or(Parsed::Failed, Parsed::Value),
    }
}

/// Read `iss` or `aud` the way `jsonwebtoken` 11 reads them.
///
/// A string, or an array holding only strings, is a value. `null` is absent.
fn names<'a, 'py>(claim: Option<&'a Bound<'py, PyAny>>) -> Parsed<&'a Bound<'py, PyAny>> {
    match claim {
        None => Parsed::Absent,
        Some(value) if value.is_none() => Parsed::Absent,
        Some(value) if value.is_instance_of::<PyString>() => Parsed::Value(value),
        Some(value) => match value.cast::<PyList>() {
            Ok(items) if items.iter().all(|item| item.is_instance_of::<PyString>()) => {
                Parsed::Value(value)
            }
            _ => Parsed::Failed,
        },
    }
}

/// The registered claims a token carries, each looked up once.
struct Registered<'py> {
    exp: Option<Bound<'py, PyAny>>,
    nbf: Option<Bound<'py, PyAny>>,
    sub: Option<Bound<'py, PyAny>>,
    iss: Option<Bound<'py, PyAny>>,
    aud: Option<Bound<'py, PyAny>>,
}

impl<'py> Registered<'py> {
    /// Look up every registered claim `claims` carries.
    fn of(claims: &Bound<'py, PyDict>) -> PyResult<Self> {
        Ok(Self {
            exp: claims.get_item("exp")?,
            nbf: claims.get_item("nbf")?,
            sub: claims.get_item("sub")?,
            iss: claims.get_item("iss")?,
            aud: claims.get_item("aud")?,
        })
    }

    /// Return the claim one of the names in `SPEC_CLAIMS` stands for.
    fn named(&self, name: &str) -> Option<&Bound<'py, PyAny>> {
        match name {
            "exp" => self.exp.as_ref(),
            "nbf" => self.nbf.as_ref(),
            "sub" => self.sub.as_ref(),
            "iss" => self.iss.as_ref(),
            _ => self.aud.as_ref(),
        }
    }
}

/// Whether `name` is a string in the accepted set.
fn accepts(name: &Bound<'_, PyAny>, accepted: &HashSet<String>) -> bool {
    name.cast::<PyString>()
        .ok()
        .and_then(|text| text.to_str().ok())
        .is_some_and(|text| accepted.contains(text))
}

/// Whether the names a claim carries meet the accepted set.
///
/// A string must be accepted. An array must share a member with the set, so
/// an empty array never does.
fn meets(found: &Bound<'_, PyAny>, accepted: &HashSet<String>) -> bool {
    match found.cast::<PyList>() {
        Ok(items) => items.iter().any(|name| accepts(&name, accepted)),
        Err(_) => accepts(found, accepted),
    }
}

fn algorithm_of(name: &str) -> PyResult<Algorithm> {
    match name {
        "HS256" => Ok(Algorithm::HS256),
        "HS384" => Ok(Algorithm::HS384),
        "HS512" => Ok(Algorithm::HS512),
        "RS256" => Ok(Algorithm::RS256),
        "RS384" => Ok(Algorithm::RS384),
        "RS512" => Ok(Algorithm::RS512),
        "PS256" => Ok(Algorithm::PS256),
        "PS384" => Ok(Algorithm::PS384),
        "PS512" => Ok(Algorithm::PS512),
        "ES256" => Ok(Algorithm::ES256),
        "ES384" => Ok(Algorithm::ES384),
        "EdDSA" => Ok(Algorithm::EdDSA),
        other => Err(PyValueError::new_err(format!(
            "unsupported algorithm: {other}"
        ))),
    }
}

fn decoding_key(algorithm: Algorithm, key: &[u8], format: &str) -> PyResult<DecodingKey> {
    if format == "jwk" {
        let jwk: Jwk = serde_json::from_slice(key)
            .map_err(|error| PyValueError::new_err(format!("invalid JWK: {error}")))?;
        return DecodingKey::from_jwk(&jwk)
            .map_err(|error| PyValueError::new_err(format!("invalid JWK: {error}")));
    }
    let built = match algorithm {
        Algorithm::HS256 | Algorithm::HS384 | Algorithm::HS512 => {
            return DecodingKey::from_secret(key)
                .map_err(|error| PyValueError::new_err(format!("invalid key: {error}")))
        }
        Algorithm::RS256
        | Algorithm::RS384
        | Algorithm::RS512
        | Algorithm::PS256
        | Algorithm::PS384
        | Algorithm::PS512 => DecodingKey::from_rsa_pem(key),
        Algorithm::ES256 | Algorithm::ES384 => DecodingKey::from_ec_pem(key),
        Algorithm::EdDSA => DecodingKey::from_ed_pem(key),
        other => {
            return Err(PyValueError::new_err(format!(
                "unsupported algorithm: {other:?}"
            )))
        }
    };
    built.map_err(|error| PyValueError::new_err(format!("invalid key: {error}")))
}

/// Convert parsed claims into Python objects.
fn value_to_py(py: Python<'_>, value: &Value) -> PyResult<Py<PyAny>> {
    Ok(match value {
        Value::Null => py.None(),
        Value::Bool(flag) => flag.into_pyobject(py)?.to_owned().unbind().into_any(),
        Value::Number(number) => {
            if let Some(signed) = number.as_i64() {
                signed.into_pyobject(py)?.unbind().into_any()
            } else if let Some(unsigned) = number.as_u64() {
                unsigned.into_pyobject(py)?.unbind().into_any()
            } else {
                number
                    .as_f64()
                    .unwrap_or(f64::NAN)
                    .into_pyobject(py)?
                    .unbind()
                    .into_any()
            }
        }
        Value::String(text) => text.into_pyobject(py)?.unbind().into_any(),
        Value::Array(items) => {
            let list = PyList::empty(py);
            for item in items {
                list.append(value_to_py(py, item)?)?;
            }
            list.unbind().into_any()
        }
        Value::Object(fields) => {
            let dict = PyDict::new(py);
            for (name, item) in fields {
                dict.set_item(name.as_str(), value_to_py(py, item)?)?;
            }
            dict.unbind().into_any()
        }
    })
}

/// A JSON value read in full and kept nowhere.
///
/// Reading through `deserialize_any` checks what building a `Value` checks:
/// every number in range, every string well formed, and the nesting limit.
/// Nothing is allocated, because the claims are built once, in Python.
struct Checked;

impl<'de> Deserialize<'de> for Checked {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserializer.deserialize_any(CheckedVisitor)
    }
}

/// Visits a JSON value for `Checked`, descending into every array and object.
struct CheckedVisitor;

impl<'de> Visitor<'de> for CheckedVisitor {
    type Value = Checked;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("a JSON value")
    }

    fn visit_bool<E>(self, _: bool) -> Result<Checked, E> {
        Ok(Checked)
    }

    fn visit_i64<E>(self, _: i64) -> Result<Checked, E> {
        Ok(Checked)
    }

    fn visit_u64<E>(self, _: u64) -> Result<Checked, E> {
        Ok(Checked)
    }

    fn visit_f64<E>(self, _: f64) -> Result<Checked, E> {
        Ok(Checked)
    }

    fn visit_str<E>(self, _: &str) -> Result<Checked, E> {
        Ok(Checked)
    }

    fn visit_unit<E>(self) -> Result<Checked, E> {
        Ok(Checked)
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut items: A) -> Result<Checked, A::Error> {
        while items.next_element::<Checked>()?.is_some() {}
        Ok(Checked)
    }

    fn visit_map<A: MapAccess<'de>>(self, mut fields: A) -> Result<Checked, A::Error> {
        while fields.next_key::<Checked>()?.is_some() {
            fields.next_value::<Checked>()?;
        }
        Ok(Checked)
    }
}

/// Registered claims `check_registered` reads with the crate's own rules.
///
/// Every other required claim only has to be present and not `null`.
const SPEC_CLAIMS: [&str; 5] = ["aud", "exp", "iss", "nbf", "sub"];

/// Media type prefix RFC 7515 lets a `typ` header leave out.
const APPLICATION: &str = "application/";

/// Types a token may declare when no type is required.
///
/// `JWT` and `JOSE` are what issuers write when they type nothing in
/// particular, and `at+jwt` is the access token type of RFC 9068. Anything
/// else names another kind of token, such as a proof of possession or a logout token,
/// which is signed by the same keys and must never pass as an access token.
const ACCESS_TYPES: [&str; 3] = ["jwt", "jose", "at+jwt"];

/// Return a `typ` value without the `application/` prefix RFC 7515 allows.
///
/// Matched without regard to case, because a media type is compared that way.
fn without_application(declared: &str) -> &str {
    match (
        declared.get(..APPLICATION.len()),
        declared.get(APPLICATION.len()..),
    ) {
        (Some(prefix), Some(rest)) if prefix.eq_ignore_ascii_case(APPLICATION) => rest,
        _ => declared,
    }
}

/// Check the `typ` header against the type this verifier requires, if any.
///
/// With no type required, a token that declares none passes, and so does one
/// declaring an access token type. With one required, the token must declare
/// exactly that type.
fn type_accepted(declared: Option<&str>, required: Option<&str>) -> bool {
    match (declared.map(without_application), required) {
        (None, required) => required.is_none(),
        (Some(found), None) => ACCESS_TYPES
            .iter()
            .any(|name| found.eq_ignore_ascii_case(name)),
        (Some(found), Some(expected)) => found.eq_ignore_ascii_case(expected),
    }
}

/// A verifier holding one key per `kid` plus an optional default key.
#[pyclass(frozen, module = "grelmicro_core")]
pub struct Verifier {
    keys: HashMap<String, (DecodingKey, Validation)>,
    fallback: Option<(DecodingKey, Validation)>,
    spec_required: Vec<String>,
    leeway: u64,
    extra_required: Vec<String>,
    audience: Option<HashSet<String>>,
    issuer: Option<HashSet<String>>,
    token_type: Option<String>,
    reader: Option<Py<PyAny>>,
}

/// Check the `aud` claim, which RFC 7519 allows to be a string or an array.
///
/// `jsonwebtoken` reads this through a permissive parse and treats a value it
/// could not parse as absent, so a token carrying `aud: 1` or `aud: [1, 2]`
/// passes an audience check it never matched. A claim of the wrong shape is
/// refused here rather than ignored.
///
/// A claim that is absent still passes. An AWS Cognito access token carries no
/// `aud` at all, and `required` is what insists on one.
///
/// `accepted` being `None` means the service answers to no audience, which
/// RFC 7519 says must refuse a token that carries one. That is checked here
/// rather than left to the crate, because the crate reads a wrongly typed
/// `aud` as absent and would let `aud: 1` through where it refuses
/// `aud: "other"`.
fn audience_matches(claim: Option<&Bound<'_, PyAny>>, accepted: Option<&HashSet<String>>) -> bool {
    let matches = |name: &Bound<'_, PyAny>| accepted.is_some_and(|names| accepts(name, names));
    match claim {
        None => true,
        Some(value) if value.is_none() => true,
        Some(value) if value.is_instance_of::<PyString>() => matches(value),
        Some(value) => value.cast::<PyList>().is_ok_and(|items| {
            !items.is_empty()
                && items.iter().all(|item| item.is_instance_of::<PyString>())
                && items.iter().any(|item| matches(&item))
        }),
    }
}

/// Check the `iss` claim, which RFC 7519 defines as a single `StringOrURI`.
///
/// An array is not a valid issuer, so a token carrying one is refused rather
/// than matched against its members. A wrongly typed `iss` is refused whether
/// or not an issuer is configured, for the same reason the audience is.
fn issuer_matches(claim: Option<&Bound<'_, PyAny>>, accepted: Option<&HashSet<String>>) -> bool {
    match claim {
        None => true,
        Some(value) if value.is_none() => true,
        Some(value) if value.is_instance_of::<PyString>() => {
            accepted.is_none_or(|names| accepts(value, names))
        }
        Some(_) => false,
    }
}

/// Message for a token that names no key and finds no default.
fn no_kid() -> String {
    "token carries no kid".to_string()
}

impl Verifier {
    /// Pick the key the token's `kid` names, or the key for tokens without one.
    ///
    /// The declared type is checked first, so a token of another kind is
    /// refused before it can mark the key set stale by naming an unknown key.
    fn select(&self, token: &str) -> Result<&(DecodingKey, Validation), PyErr> {
        let header =
            decode_header(token).map_err(|error| rejected(reason_of(&error), error.to_string()))?;
        if !type_accepted(header.typ.as_deref(), self.token_type.as_deref()) {
            return Err(rejected("type", "token type not accepted".to_string()));
        }
        match header.kid {
            Some(kid) => self
                .keys
                .get(&kid)
                .ok_or_else(|| rejected("unknown-key", format!("no key for kid {kid}"))),
            // With no `kid` the default key answers, and a lone registered
            // key answers for it when there is no default.
            None => match &self.fallback {
                Some(found) => Ok(found),
                None if self.keys.len() == 1 => self
                    .keys
                    .values()
                    .next()
                    .ok_or_else(|| rejected("unknown-key", no_kid())),
                None => Err(rejected("unknown-key", no_kid())),
            },
        }
    }

    /// Verify the signature of `token` and return its payload as JSON bytes.
    ///
    /// The crate reads the registered claims, and refuses a payload that
    /// repeats `exp`, `nbf`, `sub`, `iss` or `aud`. `Checked` then reads every
    /// value and keeps none, refusing a payload that is not one JSON object,
    /// holds a number out of range or nests 127 levels or deeper. Each is
    /// refused as `malformed`, as `verify` refuses it.
    fn payload_of(&self, token: &str) -> Result<Vec<u8>, PyErr> {
        let (key, validation) = self.select(token)?;
        decode::<Checked>(token, key, validation)
            .map_err(|error| rejected(reason_of(&error), error.to_string()))?;
        token
            .split('.')
            .nth(1)
            .and_then(|segment| URL_SAFE_NO_PAD.decode(segment).ok())
            .ok_or_else(|| rejected("malformed", "payload is not base64url".to_string()))
    }

    /// Check the claims of a token whose signature verified.
    ///
    /// Every check the crate was told to skip runs here, in the order and
    /// with the reading the crate gives it, on the claims the caller gets.
    /// A refusal carries the token's `sub`, which can be trusted now.
    fn check(&self, claims: &Bound<'_, PyDict>) -> PyResult<()> {
        let registered = Registered::of(claims)?;
        let subject = match text(registered.sub.as_ref()) {
            Parsed::Value(found) => {
                Some(found.to_str()?.to_string()).filter(|found| !found.is_empty())
            }
            _ => None,
        };
        let subject = subject.as_deref();
        self.check_registered(&registered, subject)?;
        // A token carrying `cnf` (RFC 7800) is bound to a key, and is only
        // good together with proof that the caller holds that key. Nothing
        // here checks such a proof, so accepting the token would drop the
        // binding its issuer asked for. Null counts as absent, as it does
        // for every required claim.
        if claims
            .get_item("cnf")?
            .is_some_and(|value| !value.is_none())
        {
            return Err(refused_with("binding", "token is bound to a key", subject));
        }
        for name in &self.extra_required {
            // A claim written as `null` is absent, not present with no
            // value. The registered claims are read this way by the crate,
            // so reading these any other way would make `required` a weaker
            // promise for the claims a caller adds than for the ones the
            // RFC names.
            if claims.get_item(name)?.is_none_or(|value| value.is_none()) {
                return Err(refused_with(
                    "missing-claim",
                    &format!("missing required claim {name}"),
                    subject,
                ));
            }
        }
        // Run unconditionally. A token carrying a wrongly typed `aud` or
        // `iss` must be refused whether or not a policy names one, because
        // the crate reads such a claim as absent.
        if !audience_matches(registered.aud.as_ref(), self.audience.as_ref()) {
            return Err(refused_with("audience", "InvalidAudience", subject));
        }
        if !issuer_matches(registered.iss.as_ref(), self.issuer.as_ref()) {
            return Err(refused_with("issuer", "InvalidIssuer", subject));
        }
        Ok(())
    }

    /// Run the registered claim checks `jsonwebtoken` 11 runs, in its order.
    ///
    /// The crate is built to check the signature and the algorithm alone, so
    /// each claim is read here the way the crate reads it: the required
    /// registered claims, the shape of `exp` and `nbf`, then expiry, the start
    /// of validity, the issuer and the audience. The leeway widens both time
    /// checks, and `nbf` is always checked, which the crate leaves off by
    /// default.
    fn check_registered(&self, registered: &Registered<'_>, subject: Option<&str>) -> PyResult<()> {
        for name in &self.spec_required {
            let found = registered.named(name);
            let present = match name.as_str() {
                "exp" | "nbf" => matches!(numeric(found), Parsed::Value(_)),
                "sub" => matches!(text(found), Parsed::Value(_)),
                _ => matches!(names(found), Parsed::Value(_)),
            };
            if !present {
                return Err(refused(
                    ErrorKind::MissingRequiredClaim(name.clone()),
                    subject,
                ));
            }
        }
        let expires = numeric(registered.exp.as_ref());
        let starts = numeric(registered.nbf.as_ref());
        if expires == Parsed::Failed {
            return Err(refused(
                ErrorKind::InvalidClaimFormat("exp".to_string()),
                subject,
            ));
        }
        if starts == Parsed::Failed {
            return Err(refused(
                ErrorKind::InvalidClaimFormat("nbf".to_string()),
                subject,
            ));
        }
        // Wrapping, as the crate's own arithmetic does in a release build.
        let now = get_current_timestamp();
        if let Parsed::Value(exp) = expires {
            if exp < now.wrapping_sub(self.leeway) {
                return Err(refused(ErrorKind::ExpiredSignature, subject));
            }
        }
        if let Parsed::Value(nbf) = starts {
            if nbf > now.wrapping_add(self.leeway) {
                return Err(refused(ErrorKind::ImmatureSignature, subject));
            }
        }
        if let (Some(accepted), Parsed::Value(found)) =
            (&self.issuer, names(registered.iss.as_ref()))
        {
            if !meets(found, accepted) {
                return Err(refused(ErrorKind::InvalidIssuer, subject));
            }
        }
        match (&self.audience, names(registered.aud.as_ref())) {
            (None, Parsed::Value(_)) => Err(refused(ErrorKind::InvalidAudience, subject)),
            (Some(accepted), Parsed::Value(found)) if !meets(found, accepted) => {
                Err(refused(ErrorKind::InvalidAudience, subject))
            }
            _ => Ok(()),
        }
    }
}

#[pymethods]
impl Verifier {
    /// Build a verifier from `(kid, algorithm, key)` triples and a claim policy.
    ///
    /// A `kid` of `None` registers the key used for tokens with no `kid`
    /// header. PEM material is parsed here, never per verification.
    /// `token_type` requires every token to declare that type, such as
    /// `at+jwt`, instead of accepting any access token type. `reader` turns
    /// the verified payload bytes into a dict for `verified_claims`.
    #[new]
    #[pyo3(signature = (keys, *, audience=None, issuer=None, leeway=0, required=None, token_type=None, reader=None))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        keys: KeySpec,
        audience: Option<Vec<String>>,
        issuer: Option<Vec<String>>,
        leeway: u64,
        required: Option<Vec<String>>,
        token_type: Option<String>,
        reader: Option<Py<PyAny>>,
    ) -> PyResult<Self> {
        if keys.is_empty() {
            return Err(PyValueError::new_err("at least one key is required"));
        }
        let token_type = match token_type {
            Some(named) if without_application(&named).is_empty() => {
                return Err(PyValueError::new_err("token_type must name a type"));
            }
            Some(named) => Some(without_application(&named).to_string()),
            None => None,
        };
        let required: HashSet<String> = required
            .unwrap_or_else(|| vec!["exp".to_string()])
            .into_iter()
            .collect();

        let extra_required: Vec<String> = required
            .iter()
            .filter(|name| !SPEC_CLAIMS.contains(&name.as_str()))
            .cloned()
            .collect();
        let spec_required: Vec<String> = required
            .iter()
            .filter(|name| SPEC_CLAIMS.contains(&name.as_str()))
            .cloned()
            .collect();

        let audience = audience.unwrap_or_default();
        let issuer = issuer.unwrap_or_default();
        let accepted_audience: Option<HashSet<String>> =
            (!audience.is_empty()).then(|| audience.iter().cloned().collect());
        let accepted_issuer: Option<HashSet<String>> =
            (!issuer.is_empty()).then(|| issuer.iter().cloned().collect());

        let mut registered = HashMap::with_capacity(keys.len());
        let mut fallback = None;
        for (kid, name, material, format) in keys {
            let algorithm = algorithm_of(&name)?;
            let key = decoding_key(algorithm, &material, &format)?;
            let mut validation = Validation::new(algorithm);
            // The crate checks the signature and the algorithm. Every claim
            // is checked by `check` once the signature verified.
            validation.validate_exp = false;
            validation.validate_nbf = false;
            validation.validate_aud = false;
            validation.required_spec_claims.clear();
            match kid {
                Some(kid) => {
                    registered.insert(kid, (key, validation));
                }
                None => fallback = Some((key, validation)),
            }
        }
        Ok(Self {
            keys: registered,
            fallback,
            spec_required,
            leeway,
            extra_required,
            audience: accepted_audience,
            issuer: accepted_issuer,
            token_type,
            reader,
        })
    }

    /// Verify `token` and return its claims as a dict, built by the core.
    ///
    /// Raises `CoreVerificationError(reason, detail, subject)` for a token
    /// that fails any check. Kept for the grelmicro releases that read the
    /// claims from here. Newer ones call `verified_claims`.
    fn verify(&self, py: Python<'_>, token: &str) -> PyResult<Py<PyAny>> {
        let payload = py.detach(|| self.payload_of(token))?;
        let value: Value = serde_json::from_slice(&payload)
            .map_err(|error| rejected("malformed", error.to_string()))?;
        let claims = value_to_py(py, &value)?.into_bound(py);
        self.checked(claims).map(Bound::unbind)
    }

    /// Verify `token` and return the claims `reader` reads from its payload.
    ///
    /// The core checks the key, the algorithm, the declared type, the `crit`
    /// header and the signature, and refuses a payload that is not one JSON
    /// object or that repeats a registered claim. `reader` then builds the
    /// claims from the payload bytes, and the claim policy is checked on
    /// that dict, the one returned.
    ///
    /// Raises `CoreVerificationError(reason, detail, subject)` for a token
    /// that fails any check, and `ValueError` when the verifier was built
    /// without a `reader`.
    fn verified_claims<'py>(&self, py: Python<'py>, token: &str) -> PyResult<Bound<'py, PyAny>> {
        let reader = self
            .reader
            .as_ref()
            .ok_or_else(|| PyValueError::new_err("this verifier was built without a reader"))?;
        let payload = py.detach(|| self.payload_of(token))?;
        let claims = reader
            .bind(py)
            .call1((PyBytes::new(py, &payload),))
            .map_err(|error| {
                // Only a payload the reader refuses is malformed. Any other
                // failure, such as running out of memory, is not the token's.
                if error.is_instance_of::<PyValueError>(py) {
                    rejected("malformed", "payload is not JSON".to_string())
                } else {
                    error
                }
            })?;
        self.checked(claims)
    }
}

impl Verifier {
    /// Return `claims` once it is a dict that passes the claim policy.
    fn checked<'py>(&self, claims: Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        let Ok(dict) = claims.cast::<PyDict>() else {
            return Err(rejected(
                "malformed",
                "claims are not an object".to_string(),
            ));
        };
        self.check(dict)?;
        Ok(claims)
    }
}

/// Return the raw SHA-256 digest of `token`.
///
/// Used as a cache key, so a verified token is remembered without the token
/// itself being held in memory. The digest is returned as 32 raw bytes rather
/// than as hex: hex doubles the key and costs more to format than the hash
/// costs to compute.
#[pyfunction]
fn sha256_digest<'py>(py: Python<'py>, token: &str) -> Bound<'py, PyBytes> {
    let computed = digest::digest(&digest::SHA256, token.as_bytes());
    PyBytes::new(py, computed.as_ref())
}

/// Return the `alg` and `kid` of `token` without verifying its signature.
#[pyfunction]
fn unverified_header(py: Python<'_>, token: &str) -> PyResult<Py<PyAny>> {
    let header =
        decode_header(token).map_err(|error| rejected(reason_of(&error), error.to_string()))?;
    let dict = PyDict::new(py);
    dict.set_item("alg", format!("{:?}", header.alg))?;
    dict.set_item("kid", header.kid)?;
    Ok(dict.unbind().into_any())
}

/// A private key parsed once, with the algorithm it signs under.
enum SigningKey {
    /// An RSA key and its padding, PKCS #1 v1.5 or PSS.
    Rsa(RsaKeyPair, &'static dyn RsaEncoding),
    /// An ECDSA key, signing in the fixed-width form a JWS carries.
    Ecdsa(EcdsaKeyPair),
    /// An Ed25519 key.
    Ed25519(Ed25519KeyPair),
}

/// PEM label of a PKCS #8 key, for any algorithm.
const PKCS8: &str = "PRIVATE KEY";

/// PEM label of a key encrypted under a passphrase.
const ENCRYPTED: &str = "ENCRYPTED PRIVATE KEY";

/// PEM labels a private key is written under, in any format this reads.
const PRIVATE_KEY_LABELS: [&str; 4] = [PKCS8, "RSA PRIVATE KEY", "EC PRIVATE KEY", ENCRYPTED];

/// Build the error for a key that cannot sign under `algorithm`.
///
/// The key is never part of the message: it is a credential and the message
/// reaches logs.
fn unusable(algorithm: &str, needs: &str) -> PyErr {
    PyValueError::new_err(format!("{algorithm} needs {needs}"))
}

/// Parse an RSA key from PKCS #8 or PKCS #1, which `RSA PRIVATE KEY` labels.
///
/// Both constructors check the key's consistency and accept 2048 to 8192 bits,
/// so a corrupt or short key fails here rather than at its first signature.
fn rsa_key(
    algorithm: &str,
    label: &str,
    der: &[u8],
    encoding: &'static dyn RsaEncoding,
) -> PyResult<SigningKey> {
    let parsed = match label {
        PKCS8 => RsaKeyPair::from_pkcs8(der),
        "RSA PRIVATE KEY" => RsaKeyPair::from_der(der),
        _ => return Err(unusable(algorithm, "an RSA private key")),
    };
    parsed
        .map(|pair| SigningKey::Rsa(pair, encoding))
        .map_err(|_| unusable(algorithm, "a valid RSA private key of 2048 to 8192 bits"))
}

/// Parse an ECDSA key from PKCS #8 or SEC 1, which `EC PRIVATE KEY` labels.
///
/// The curve is checked against the algorithm, so a P-384 key never signs
/// under `ES256`.
fn ecdsa_key(
    algorithm: &str,
    label: &str,
    der: &[u8],
    curve: &'static EcdsaSigningAlgorithm,
) -> PyResult<SigningKey> {
    let parsed = match label {
        PKCS8 => EcdsaKeyPair::from_pkcs8(curve, der),
        "EC PRIVATE KEY" => EcdsaKeyPair::from_private_key_der(curve, der),
        _ => return Err(unusable(algorithm, "an EC private key")),
    };
    parsed
        .map(SigningKey::Ecdsa)
        .map_err(|_| unusable(algorithm, "a valid EC private key on its curve"))
}

/// Parse the PEM `material` into a key that signs under `algorithm`.
fn signing_key(algorithm: &str, material: &[u8]) -> PyResult<SigningKey> {
    let documents = pem::parse_many(material)
        .map_err(|_| PyValueError::new_err("the private key is not a PEM document"))?;
    if documents.is_empty() {
        return Err(PyValueError::new_err(
            "the private key is not a PEM document",
        ));
    }
    // A key file can carry other blocks ahead of the key, such as the curve
    // parameters `openssl ecparam -genkey` writes, or a certificate.
    let document = documents
        .iter()
        .find(|document| PRIVATE_KEY_LABELS.contains(&document.tag()))
        .ok_or_else(|| PyValueError::new_err("the PEM document holds no private key"))?;
    let label = document.tag();
    if label == ENCRYPTED {
        return Err(PyValueError::new_err(
            "the private key is encrypted, decrypt it before passing it",
        ));
    }
    let der = document.contents();
    match algorithm {
        "RS256" => rsa_key(algorithm, label, der, &signature::RSA_PKCS1_SHA256),
        "RS384" => rsa_key(algorithm, label, der, &signature::RSA_PKCS1_SHA384),
        "RS512" => rsa_key(algorithm, label, der, &signature::RSA_PKCS1_SHA512),
        "PS256" => rsa_key(algorithm, label, der, &signature::RSA_PSS_SHA256),
        "PS384" => rsa_key(algorithm, label, der, &signature::RSA_PSS_SHA384),
        "PS512" => rsa_key(algorithm, label, der, &signature::RSA_PSS_SHA512),
        "ES256" => ecdsa_key(
            algorithm,
            label,
            der,
            &signature::ECDSA_P256_SHA256_FIXED_SIGNING,
        ),
        "ES384" => ecdsa_key(
            algorithm,
            label,
            der,
            &signature::ECDSA_P384_SHA384_FIXED_SIGNING,
        ),
        "EdDSA" if label == PKCS8 => Ed25519KeyPair::from_pkcs8(der)
            .map(SigningKey::Ed25519)
            .map_err(|_| unusable(algorithm, "a valid Ed25519 private key")),
        "EdDSA" => Err(unusable(algorithm, "an Ed25519 private key in PKCS #8")),
        other => Err(PyValueError::new_err(format!(
            "unsupported signing algorithm: {other}"
        ))),
    }
}

/// Signs bytes with one private key, parsed and checked when it is built.
#[pyclass(frozen, module = "grelmicro_core")]
pub struct Signer {
    key: SigningKey,
    random: SystemRandom,
}

impl Signer {
    /// Return the raw JWS signature of `data`.
    fn signature(&self, data: &[u8]) -> Result<Vec<u8>, aws_lc_rs::error::Unspecified> {
        match &self.key {
            SigningKey::Rsa(pair, encoding) => {
                let mut signed = vec![0; pair.public_modulus_len()];
                pair.sign(*encoding, &self.random, data, &mut signed)?;
                Ok(signed)
            }
            SigningKey::Ecdsa(pair) => Ok(pair.sign(&self.random, data)?.as_ref().to_vec()),
            SigningKey::Ed25519(pair) => Ok(pair.sign(data).as_ref().to_vec()),
        }
    }
}

#[pymethods]
impl Signer {
    /// Build a signer from a PEM private key and the algorithm it signs under.
    ///
    /// RSA keys are read from PKCS #8 or PKCS #1, EC keys from PKCS #8 or
    /// SEC 1, and Ed25519 keys from PKCS #8. An encrypted key is refused.
    #[new]
    fn new(algorithm: &str, key: &[u8]) -> PyResult<Self> {
        Ok(Self {
            key: signing_key(algorithm, key)?,
            random: SystemRandom::new(),
        })
    }

    /// Sign `data` and return the raw signature a JWS carries.
    ///
    /// An ECDSA signature is the fixed-width `r || s` form, not DER.
    fn sign<'py>(&self, py: Python<'py>, data: &[u8]) -> PyResult<Bound<'py, PyBytes>> {
        let signed = py
            .detach(|| self.signature(data))
            .map_err(|_| PyValueError::new_err("signing failed"))?;
        Ok(PyBytes::new(py, &signed))
    }
}

// Declared free-threading safe rather than left to the binding default. A
// module that does not declare this makes CPython turn the GIL back on when
// it is imported, which would silently cost every other extension in the
// process its parallelism. Nothing here needs the GIL: `Verifier` and `Signer`
// are frozen, hold only what construction put in them, and are never mutated
// afterwards, which the `frozen` attribute makes the compiler enforce.
#[pymodule(gil_used = false)]
fn grelmicro_core(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<Verifier>()?;
    module.add_class::<Signer>()?;
    module.add_function(wrap_pyfunction!(unverified_header, module)?)?;
    module.add_function(wrap_pyfunction!(sha256_digest, module)?)?;
    module.add(
        "CoreVerificationError",
        module.py().get_type::<CoreVerificationError>(),
    )?;
    Ok(())
}
