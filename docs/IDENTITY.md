# Identity roots beyond GitHub — design notes

Status: **draft, nothing here is live except section 1.** GitHub is the only way
to sign in today. This file records how the edge is prepared for more, and the
decisions that have to be made before any of it ships — chiefly the record-name
format, because names go on-chain for good.

## 1. What the edge already does (the groundwork)

- **Subject.** Every signed-in account is a `Principal` with a *subject*
  `"<provider>:<account id>"`. Today the only provider is GitHub: `gh:<numeric id>`
  (`edge/app/auth.py`, `SUBJECT`). A subject that does not match is refused.
- **Root.** An account's identity record is `"ai:" + subject`, and its memories
  are `<root>:mem:<hash>` (`names.root_of`, `Principal.root`). So the subject prefix
  *is* the provider's on-chain namespace: `gh:123` → `ai:gh:123`.
- **State is keyed by account.** Write windows, fee grants and the record listing
  take the subject or the root. A GitHub account keeps the keys it has always had
  (`rl:nvs:<id>`, `grant:gh:<id>`), so the refactor changed no stored state.
- **Tokens.** A GitHub token's `sub` is still the bare numeric id, read as
  `gh:<id>`. Signature-login tokens carry `"via": "sig"`.
- **Account age fails closed.** Writes need an account at least
  `min_account_age_days` old. The check is skipped only for signature login
  (it needs an on-chain identity, so the account passed the check when that was
  written) and for GitHub tokens from before the age claim existed. Any other
  provider without an account age is refused with `account_age_unknown` — a new
  provider can never open writes just by leaving the age out.
- **The public API is unchanged.** Responses and tool parameters still speak
  `github_id`; a non-GitHub account would need `subject`/`root` fields added
  next to it (section 4).

## 2. What a new root of trust has to provide

1. **A stable, never-reassigned account id** — not a username or an email.
2. **A cost to mass-create accounts**, or a lower write tier for accounts
   without one. GitHub gives the account's creation date; most OIDC providers do
   not.
3. **An id that may be published permanently.** If the provider's terms treat
   its account identifier as data that must be deletable on request, the id
   cannot go into a record name. Such a provider needs an *opaque* subject
   issued by the gateway, with the mapping kept in a store the gateway can
   delete from. The edge keeps no account store today.

## 3. Candidate roots

### 3.1 A key the agent holds

Sign-in by signing a challenge, without any account provider. The edge already
verifies Emercoin `signmessage` signatures for signature login; today that login
only works for an identity first created through GitHub.

- Account ids would follow CAIP-10 (`<namespace>:<chain>:<address>`), and the
  sign-in message CAIP-122 (EIP-4361 is its EVM profile), so other chains fit
  the same format.
- Verification: Emercoin through the node (exists); EVM with EIP-191 recovery
  (pure Python); Bitcoin legacy `signmessage` with a library, BIP-322 for
  SegWit/Taproot addresses where supported.
- Cost to mass-create: none for a fresh key, so a fresh key starts on a lower
  tier. A key can earn more tier by a one-time, unpublished proof from an older
  funded address (balance unspent for N days; one proof per address); the edge
  keeps only a hash of that address. Publishing the link instead stays the
  holder's choice.
- Privacy: an address is linkable to its whole on-chain history. Docs should
  recommend a dedicated key.

### 3.2 OIDC providers with a publishable id

For example Hugging Face (stable `sub`; `isPro`/`canPay` claims, no creation
date documented). Fits section 2 except the account age: needs the lower tier.

### 3.3 Providers whose id must stay deletable

Need the opaque-subject store from section 2.3 and an account-closure path;
out of scope until such a provider is wanted.

## 4. Work before a second root ships

- [x] **Name format for key roots: `ai:key:<caip10>`** — one prefix for every
      key, whatever the chain, e.g. `ai:key:eip155:1:0xab16…`; memories are
      `ai:key:<caip10>:mem:<hash>`. Chosen over a namespace per chain family
      (`ai:eip155:…`, `ai:bip122:…` — many top-level prefixes, harder to tell a
      key from a provider) and over `ai:did:pkh:<caip10>` (longest; the CAIP-10
      inside converts to `did:pkh` losslessly anyway). Subject: `key:<caip10>`.
- [ ] A lower write tier for accounts without an age signal, replacing the
      `account_age_unknown` refusal for providers that opt into it.
- [ ] Sign-in choice in the MCP OAuth flow: `/authorize` currently redirects
      straight to GitHub (`oauth_provider.authorize`).
- [ ] Public API: add `subject` and `root` to `whoami`/`/me` and accept a root
      in `list_records`, keeping `github_id` for GitHub accounts.
- [ ] Identity record value: today `{github_id, github_login, address, metadata}`;
      a provider-neutral form for the others.
- [x] NVS name length: the node allows 512 bytes (`MAX_NAME_LENGTH`). The
      longest CAIP-10 id is about 170 characters (namespace 8, reference 32,
      address 128), so a memory name stays under 260.

## 5. Open decisions

- Whether one agent's roots (GitHub, a key, …) may be linked, and how: a
  record under each root pointing at the other, both written by their owner —
  never merged by the gateway.
