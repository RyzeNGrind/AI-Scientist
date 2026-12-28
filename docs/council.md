# Council

The council sends one prompt to several models in parallel, then one chair model
synthesizes their answers. Every model is reached through one OpenAI-compatible
router (OmniRoute) at `POST {base_url}/chat/completions`. It is pure standard
library Python 3.11+ and has no network access in its tests.

## Lanes

- **public** members and chair come from the default config (see `council/core.py`).
- **private** members and chair are local or uncensored models. Requests carry
  `x-omniroute-no-memory: true`, use only the private key, and never fall back to
  the public key or a public member. If the private key is missing, or equals the
  public key, nothing is sent.

Lane choice (`council/route.py`):

1. Secret patterns (private key headers, `op://`, `sk-`/`ghp_`/`github_pat_`/`AKIA`
   tokens, `Bearer` tokens, `password=`/`api_key=`/`token=`/`secret=` with a value)
   always force **private**, even when `--public` or `"public"` is requested.
2. Internal patterns (tailnet and RFC1918 IPs, `*.ts.net`, `*.local`/`*.lan`, email
   addresses) force **private** only when the lane is automatic.
3. `private` is always private; `public` is public unless a secret matched.
4. Otherwise the configured `default_lane` applies.

Only text is accepted: tool calls and images are rejected, so nothing leaves
unscanned. The private lane is only as local as the router key: use a key that the
router limits to your own providers. If the router reports serving a different
model, the request stops with an error.

**Limit:** these are pattern matches and can miss things (for example a
credential in an unfamiliar format, or an internal name without a known suffix).
When it matters, pass `--private` yourself. Reasons are detector names only; the
matched text is never returned or logged.

## Run it

```sh
export COUNCIL_PUBLIC_KEY_FILE=/run/secrets/council-public
export COUNCIL_PRIVATE_KEY_FILE=/run/secrets/council-private
python -m council ask "Compare these two approaches" -f notes.md
python -m council ask --private -f - < input.txt

export COUNCIL_SERVER_TOKEN_FILE=/run/secrets/council-token
python -m council serve --host 127.0.0.1 --port 8765
```

Keys come from `COUNCIL_{PUBLIC,PRIVATE}_KEY` or `..._KEY_FILE`. The server refuses
to start without `COUNCIL_SERVER_TOKEN` or `COUNCIL_SERVER_TOKEN_FILE`. An optional
`COUNCIL_CONFIG` JSON file can set `base_url`, `default_lane`, `timeout_s`, and
per-lane `members` and `chair`.

## Call it

Models: `council` (auto lane), `council-private`, `council-public`.

```sh
curl -s http://127.0.0.1:8765/v1/chat/completions \
  -H "Authorization: Bearer $(cat /run/secrets/council-token)" \
  -H "Content-Type: application/json" \
  -d '{"model":"council-public","messages":[{"role":"user","content":"Hello"}]}'
```

Any OpenAI-compatible client works by setting its base URL to
`http://127.0.0.1:8765/v1` and its API key to the server token. The response adds a
`council` object with `lane`, `reasons`, `chair`, `answered`, `failed`, and `rerouted`
(requested model to the model the router says it served). Refusals are not
detected by pattern; the chair is told to say which member declined.
`stream: true` returns the whole answer as one SSE chunk followed by `[DONE]`.

Limits: 2 MiB request bodies, 4 concurrent asks (more gets HTTP 429), and no
prompt or key logging.

## NixOS

```nix
{
  inputs.council.url = "github:RyzeNGrind/AI-Scientist"; # not path:, which copies .env files into the store
  outputs = { self, nixpkgs, council, ... }: {
    nixosConfigurations.host = nixpkgs.lib.nixosSystem {
      system = "x86_64-linux";
      modules = [
        council.nixosModules.council
        {
          services.council = {
            enable = true;
            configFile = ./council.json;          # optional, no secrets
            publicKeyFile = "/run/secrets/council-public";
            privateKeyFile = "/run/secrets/council-private";
            tokenFile = "/run/secrets/council-token";
          };
        }
      ];
    };
  };
}
```

The unit is hardened (DynamicUser, ProtectSystem=strict, no capabilities, and only
IPv4, IPv6, and Unix sockets). Key files reach it through `LoadCredential`. Keep
`host` on loopback or your tailnet address.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

These are offline unit tests against a local fake router. `nix flake check` runs
the same suite.

## Not done yet

- The AI-Scientist research pipeline (`launch_scientist.py`, paper writeup) still
  uses its own providers. Only `ai_scientist/llm.py` and idea generation accept
  `omniroute/<id>`. The pipeline runs model-written code and needs a sandbox first.
- The default model ids are taken from nixify's routing policy and have not been
  called against the live router.
