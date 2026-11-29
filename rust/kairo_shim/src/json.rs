//! Minimal RFC 8259 JSON parser and compact serializer with zero dependencies.

use std::fmt::Write as _;

const MAX_DEPTH: usize = 256;

/// Any JSON value with preserved numeric text and object key order.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Json {
    Null,
    Bool(bool),
    Number(String),
    Str(String),
    Array(Vec<Json>),
    Object(Vec<(String, Json)>),
}

impl Json {
    /// Parse a complete JSON document from a UTF-8 string.
    pub fn parse(input: &str) -> Result<Self, String> {
        let mut parser = Parser {
            src: input,
            bytes: input.as_bytes(),
            pos: 0,
            depth: 0,
        };
        parser.skip_ws();
        let value = parser.parse_value()?;
        parser.skip_ws();
        if parser.pos != parser.bytes.len() {
            return Err(format!("trailing characters at byte {}", parser.pos));
        }
        Ok(value)
    }

    /// Look up a key on a JSON object.
    pub fn get(&self, key: &str) -> Option<&Self> {
        match self {
            Self::Object(pairs) => pairs.iter().rev().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }

    /// Return the inner string if this value is `Json::Str`.
    pub fn as_str(&self) -> Option<&str> {
        match self {
            Self::Str(s) => Some(s),
            _ => None,
        }
    }

    /// Return an unsigned integer if this value is a non-negative integer JSON number.
    pub fn as_u64(&self) -> Option<u64> {
        match self {
            Self::Number(raw) => raw.parse::<u64>().ok(),
            _ => None,
        }
    }

    /// Return the inner boolean if this value is `Json::Bool`.
    pub fn as_bool(&self) -> Option<bool> {
        match self {
            Self::Bool(b) => Some(*b),
            _ => None,
        }
    }

    /// Return the inner slice if this value is `Json::Array`.
    pub fn as_array(&self) -> Option<&[Self]> {
        match self {
            Self::Array(items) => Some(items),
            _ => None,
        }
    }

    /// Return the inner entries if this value is `Json::Object`.
    pub fn as_object(&self) -> Option<&[(String, Self)]> {
        match self {
            Self::Object(pairs) => Some(pairs),
            _ => None,
        }
    }

    /// Format this value as single-line compact JSON.
    pub fn to_compact_string(&self) -> String {
        let mut out = String::new();
        self.write_compact(&mut out);
        out
    }

    fn write_compact(&self, out: &mut String) {
        match self {
            Self::Null => out.push_str("null"),
            Self::Bool(true) => out.push_str("true"),
            Self::Bool(false) => out.push_str("false"),
            Self::Number(raw) => out.push_str(raw),
            Self::Str(s) => write_escaped_str(s, out),
            Self::Array(items) => {
                out.push('[');
                for (i, item) in items.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    item.write_compact(out);
                }
                out.push(']');
            }
            Self::Object(pairs) => {
                out.push('{');
                for (i, (k, v)) in pairs.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    write_escaped_str(k, out);
                    out.push(':');
                    v.write_compact(out);
                }
                out.push('}');
            }
        }
    }
}

/// Write a string literal enclosed in double quotes with RFC 8259 escapes.
pub fn write_escaped_str(s: &str, out: &mut String) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\x08' => out.push_str("\\b"),
            '\x0c' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

struct Parser<'a> {
    src: &'a str,
    bytes: &'a [u8],
    pos: usize,
    depth: usize,
}

impl<'a> Parser<'a> {
    fn skip_ws(&mut self) {
        while let Some(&b) = self.bytes.get(self.pos) {
            if matches!(b, b' ' | b'\t' | b'\r' | b'\n') {
                self.pos += 1;
            } else {
                break;
            }
        }
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn parse_value(&mut self) -> Result<Json, String> {
        let Some(b) = self.peek() else {
            return Err(format!("unexpected end of input at byte {}", self.pos));
        };
        match b {
            b'n' => {
                self.expect_bytes(b"null")?;
                Ok(Json::Null)
            }
            b't' => {
                self.expect_bytes(b"true")?;
                Ok(Json::Bool(true))
            }
            b'f' => {
                self.expect_bytes(b"false")?;
                Ok(Json::Bool(false))
            }
            b'"' => self.parse_string().map(Json::Str),
            b'[' => self.parse_array(),
            b'{' => self.parse_object(),
            b'-' | b'0'..=b'9' => self.parse_number(),
            other => Err(format!(
                "unexpected byte 0x{other:02x} at byte {}",
                self.pos
            )),
        }
    }

    fn expect_bytes(&mut self, expected: &[u8]) -> Result<(), String> {
        let end = self.pos + expected.len();
        if self.bytes.get(self.pos..end) == Some(expected) {
            self.pos = end;
            Ok(())
        } else {
            Err(format!("invalid literal at byte {}", self.pos))
        }
    }

    fn parse_number(&mut self) -> Result<Json, String> {
        let start = self.pos;
        if self.peek() == Some(b'-') {
            self.pos += 1;
        }
        match self.peek() {
            Some(b'0') => {
                self.pos += 1;
                if matches!(self.peek(), Some(b'0'..=b'9')) {
                    return Err(format!("leading zero in number at byte {start}"));
                }
            }
            Some(b'1'..=b'9') => {
                self.pos += 1;
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }
            _ => return Err(format!("invalid number at byte {start}")),
        }
        if self.peek() == Some(b'.') {
            self.pos += 1;
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(format!("missing fractional digits at byte {}", self.pos));
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            self.pos += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.pos += 1;
            }
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(format!("missing exponent digits at byte {}", self.pos));
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        Ok(Json::Number(self.src[start..self.pos].to_string()))
    }

    fn parse_string(&mut self) -> Result<String, String> {
        if self.peek() != Some(b'"') {
            return Err(format!("expected '\"' at byte {}", self.pos));
        }
        self.pos += 1;
        let mut out = String::new();
        let mut chunk_start = self.pos;
        while let Some(&b) = self.bytes.get(self.pos) {
            if b == b'"' {
                out.push_str(&self.src[chunk_start..self.pos]);
                self.pos += 1;
                return Ok(out);
            }
            if b < 0x20 {
                return Err(format!(
                    "unescaped control character 0x{b:02x} at byte {}",
                    self.pos
                ));
            }
            if b == b'\\' {
                out.push_str(&self.src[chunk_start..self.pos]);
                self.pos += 1;
                let ch = self.parse_escape()?;
                out.push(ch);
                chunk_start = self.pos;
                continue;
            }
            self.pos += 1;
        }
        Err(format!(
            "unterminated string starting before byte {}",
            self.pos
        ))
    }

    fn parse_escape(&mut self) -> Result<char, String> {
        let Some(&esc) = self.bytes.get(self.pos) else {
            return Err(format!("unterminated escape at byte {}", self.pos));
        };
        self.pos += 1;
        match esc {
            b'"' => Ok('"'),
            b'\\' => Ok('\\'),
            b'/' => Ok('/'),
            b'b' => Ok('\x08'),
            b'f' => Ok('\x0c'),
            b'n' => Ok('\n'),
            b'r' => Ok('\r'),
            b't' => Ok('\t'),
            b'u' => {
                let code = self.parse_hex4()?;
                if (0xD800..=0xDBFF).contains(&code) {
                    if self.bytes.get(self.pos..self.pos + 2) != Some(b"\\u") {
                        return Err(format!("unpaired high surrogate at byte {}", self.pos));
                    }
                    self.pos += 2;
                    let low = self.parse_hex4()?;
                    if !(0xDC00..=0xDFFF).contains(&low) {
                        return Err(format!("invalid low surrogate at byte {}", self.pos));
                    }
                    let combined =
                        0x10000 + (((u32::from(code) - 0xD800) << 10) | (u32::from(low) - 0xDC00));
                    char::from_u32(combined).ok_or_else(|| "invalid unicode scalar".to_string())
                } else if (0xDC00..=0xDFFF).contains(&code) {
                    Err(format!("unpaired low surrogate at byte {}", self.pos))
                } else {
                    char::from_u32(u32::from(code))
                        .ok_or_else(|| "invalid unicode scalar".to_string())
                }
            }
            other => Err(format!(
                "invalid escape '\\x{other:02x}' at byte {}",
                self.pos
            )),
        }
    }

    fn parse_hex4(&mut self) -> Result<u16, String> {
        let end = self.pos + 4;
        let Some(slice) = self.bytes.get(self.pos..end) else {
            return Err(format!("truncated unicode escape at byte {}", self.pos));
        };
        let mut value: u16 = 0;
        for &b in slice {
            let digit = match b {
                b'0'..=b'9' => b - b'0',
                b'a'..=b'f' => b - b'a' + 10,
                b'A'..=b'F' => b - b'A' + 10,
                _ => return Err(format!("invalid hex digit at byte {}", self.pos)),
            };
            value = (value << 4) | u16::from(digit);
        }
        self.pos = end;
        Ok(value)
    }

    fn parse_array(&mut self) -> Result<Json, String> {
        self.depth += 1;
        if self.depth > MAX_DEPTH {
            return Err("maximum JSON nesting depth exceeded".to_string());
        }
        self.pos += 1;
        self.skip_ws();
        let mut items = Vec::new();
        if self.peek() == Some(b']') {
            self.pos += 1;
            self.depth -= 1;
            return Ok(Json::Array(items));
        }
        loop {
            items.push(self.parse_value()?);
            self.skip_ws();
            match self.peek() {
                Some(b',') => {
                    self.pos += 1;
                    self.skip_ws();
                }
                Some(b']') => {
                    self.pos += 1;
                    self.depth -= 1;
                    return Ok(Json::Array(items));
                }
                _ => return Err(format!("expected ',' or ']' at byte {}", self.pos)),
            }
        }
    }

    fn parse_object(&mut self) -> Result<Json, String> {
        self.depth += 1;
        if self.depth > MAX_DEPTH {
            return Err("maximum JSON nesting depth exceeded".to_string());
        }
        self.pos += 1;
        self.skip_ws();
        let mut pairs = Vec::new();
        if self.peek() == Some(b'}') {
            self.pos += 1;
            self.depth -= 1;
            return Ok(Json::Object(pairs));
        }
        loop {
            if self.peek() != Some(b'"') {
                return Err(format!("expected object key string at byte {}", self.pos));
            }
            let key = self.parse_string()?;
            self.skip_ws();
            if self.peek() != Some(b':') {
                return Err(format!(
                    "expected ':' after object key at byte {}",
                    self.pos
                ));
            }
            self.pos += 1;
            self.skip_ws();
            let val = self.parse_value()?;
            pairs.push((key, val));
            self.skip_ws();
            match self.peek() {
                Some(b',') => {
                    self.pos += 1;
                    self.skip_ws();
                }
                Some(b'}') => {
                    self.pos += 1;
                    self.depth -= 1;
                    return Ok(Json::Object(pairs));
                }
                _ => return Err(format!("expected ',' or '}}' at byte {}", self.pos)),
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn round_trips_nested_objects_numbers_and_escapes() {
        let src = r#"{"b":1,"a":[true,false,null,-12.5e+2,"x\n\t\"\\\u0007"]}"#;
        let parsed = Json::parse(src).expect("valid json");
        assert_eq!(parsed.to_compact_string(), src);
        assert_eq!(parsed.get("b").and_then(Json::as_u64), Some(1));
        assert_eq!(
            parsed
                .get("a")
                .and_then(Json::as_array)
                .and_then(|a| a.first())
                .and_then(Json::as_bool),
            Some(true)
        );
    }

    #[test]
    fn decodes_utf16_surrogate_pairs_and_utf8() {
        let parsed = Json::parse(r#"{"emoji":"\uD83D\uDE00","text":"ohm Ω"}"#).unwrap();
        assert_eq!(parsed.get("emoji").and_then(Json::as_str), Some("😀"));
        assert_eq!(parsed.get("text").and_then(Json::as_str), Some("ohm Ω"));
    }

    #[test]
    fn rejects_invalid_json() {
        assert!(Json::parse("").is_err());
        assert!(Json::parse("{\"a\":01}").is_err());
        assert!(Json::parse("{\"a\":\"unterminated}").is_err());
        assert!(Json::parse("{\"a\":\"\u{0001}\"}").is_err());
        assert!(Json::parse("{\"a\":\"\\uD800\"}").is_err());
        assert!(Json::parse("{\"a\":1} trailing").is_err());
    }
}
