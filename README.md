# Symbol Wallet MCP

単一のSymbol Testnetアカウントで、許可先へのXYM Transferだけを扱うローカルPoC。エージェントに公開するのはstdioの4ツールです。秘密鍵はVault Transit内部で生成し、アプリは公開鍵と署名だけを使用します。Mainnet、マルチユーザー、OAuth、Multisig、Aggregate、日次予算、管理画面には対応しません。

```mermaid
flowchart LR
    A[Agent] -->|stdio| M[FastMCP]
    M --> W[Wallet Core]
    W --> P[Policy]
    W --> S[VaultSigner]
    S -->|loopback HTTP| V[Vault Transit]
    W --> R[SymbolRest]
    R -->|HTTPS| N[Symbol Testnet]
    O[管理者CLI] --> V
    O --> R
    O --> J[wallet-state.json]
    W -->|起動時に照合| J
```

## 構築

macOS / Linux、Python 3.11、uv、Docker Composeを使用します。管理CLIは `fcntl.flock` を使います。検証した組み合わせはPython 3.11.15、uv 0.11.15、Symbol SDK Python 3.3.3、MCP 1.30.0、httpx 0.28.1、PyYAML 6.0.5、Pydantic 2.14.4、Vault Community 2.2.2です。Python依存は [pyproject.toml](pyproject.toml) と [uv.lock](uv.lock)、Vaultイメージは [compose.yaml](compose.yaml) のdigestで固定しています。環境によってはPython拡張のビルドにCコンパイラが必要です。

プロジェクト直下で実行します。専用のVaultとテスト専用アドレスを使用してください。既存Walletは先に[手動移行](#既存walletの手動移行)を確認してください。**MCP Serverと管理CLIは同じ非rootユーザーで実行し、Docker操作権限は不要です。** OS管理者が設定の配置・更新を担当します。

```sh
uv sync --locked --python 3.11
# 新規構築時のみ。既存の編集用ファイルは上書きしない
cp -n config.example.yaml config.yaml
```

Vaultの起動・初期化・封印解除を含む `docker compose` 操作は、管理者がAgentから隔離された信頼できる環境で実行します。MCPと管理CLIは起動済みのVaultにループバック経由で接続します。

```sh
docker compose up -d
docker compose exec vault vault status
```

### 管理者による設定の配置・更新

[config.example.yaml](config.example.yaml) から作った編集用 `config.yaml` の `allowed_recipients` を、管理下の実在するTestnetアドレス（大文字39文字、ハイフンなし）に置き換えます。自身は指定できません。例の送金上限は10 XYM、手数料上限は1 XYMです。両方とも最小単位の整数で指定します。1 XYM は 1,000,000 最小単位です。`node_url` には信頼できるHTTPS RESTのオリジンを指定します。例の公開ノードの稼働は保証されません。設定の欠落、未知の項目、重複キー、別ネットワーク、Alias許可、鍵バージョン1以外は起動時に拒否します。

`max_transfer_amount`、`max_fee`、`key_version` は、先頭ゼロ・符号・区切り文字・引用符を含まないASCIIの10進整数で指定してください。8進数、16進数、指数表記などは起動時に拒否されます。

実行時の読み込み先は **`/etc/symbol-wallet-mcp/config.yaml` 固定**です。リポジトリやカレントディレクトリのファイルは読みません。設定にトークンを含めないでください。macOS・Linuxともに、管理者はAgentが変更できない作業場所に編集案をコピーし、その内容、特に上限、宛先、ノード、鍵名を確認します。以降の `config.yaml` はその確認済みコピーです。

```sh
# 初回のみ。既に存在するときは所有者・権限・リンクの有無を確認してから更新する
sudo mkdir -m 0755 /etc/symbol-wallet-mcp
ls -ld /etc/symbol-wallet-mcp
```

専用ディレクトリがroot所有の通常ディレクトリで、Agentから書き込み不可であることを確認します。更新時も同じディレクトリに新しい通常ファイルを作ってから切り替えます。既存の `config.yaml.new`、不審なリンク、想定外のファイルがあれば作業を止めて調べてください。

```sh
sudo install -o root -m 0644 config.yaml /etc/symbol-wallet-mcp/config.yaml.new &&
  sudo mv /etc/symbol-wallet-mcp/config.yaml.new /etc/symbol-wallet-mcp/config.yaml
ls -l /etc/symbol-wallet-mcp/config.yaml
```

設定ファイルは0644、または実行ユーザーが読める0444などのより厳しいモードにします。設定更新後はMCP Serverを再起動してください。実行中のPolicyは変わりません。許可先の変更には既存のWallet状態とオンチェーン制限との整合が必要です。不一致時は停止し、CLIが自動で制限を書き換えることはありません。

### 1. Vaultの初期化と鍵生成

このPoCではVaultを通常サーバーモードで起動し、[File Storage](https://developer.hashicorp.com/vault/docs/configuration/storage/filesystem) のデータをDockerの名前付きボリューム `vault-data` に永続化します。初回の初期化と起動ごとの封印解除（Unseal）は手動です。1-of-1、ローカルHTTP、単一ノードの構成はTestnetでのローカル検証専用です。

[Vault Dev Server Mode](https://developer.hashicorp.com/vault/docs/concepts/dev-server) の標準設定では、初期化と封印解除が自動で行われます。データはメモリ上だけに保存され、再起動時に鍵が失われるため、このPoCでは使用しません。

初回の `vault status` は未初期化・封印状態で終了コード2になり得ます。次の操作は**エージェントに共有しない管理者端末**で実行します。初期化出力のUnseal KeyとInitial Root Tokenは機密です。別々に安全に保管し、リポジトリ、チャット、コマンド引数、シェル履歴、MCP設定に残さないでください。

```sh
# 未初期化の場合に一度だけ実行。ローカルPoC専用の1-of-1構成
docker compose exec vault vault operator init -key-shares=1 -key-threshold=1
# 再起動で封印された場合も、対話入力で解除
docker compose exec vault vault operator unseal
```

封印解除後、実行ユーザーの端末で管理CLIを起動します。Transit鍵名とWallet Identityには設定の `vault.key_name` を大文字・小文字も含めてそのまま使います。既存の鍵名を小文字に書き換えないでください。

```sh
.venv/bin/python scripts/setup_wallet.py init
```

CLIは対話入力で管理者トークンを受け取ります。新規専用Vaultでは初期管理者が実行できます。MCPに管理者トークンを渡さず、管理作業後の保管・失効を管理者が行ってください。`init` はTransitを有効化し、Ed25519鍵を作成します。derived、exportable、allow_plaintext_backup、deletion_allowedがすべてfalse、auto_rotate_periodが0、唯一の鍵バージョンが1であることを読み戻します。削除禁止はVaultの初期値を検査します。

表示されたアドレスに[Testnet Faucet](https://testnet.symbol.tools/)等から設定3件の手数料とテスト送金分を入金し、反映を確認します。**秘密鍵やVaultの認証情報をFaucetに入力しないでください。**

### 2. 制限の設定と確定

以下は実際にTestnetへ送信します。許可先、ネットワーク、資金を確認してから実行します。

```sh
.venv/bin/python scripts/setup_wallet.py restrict --send-testnet
```

| 順番 | 取引の種類（type） | restrictionFlags | 今回の restrictionAdditions | 完了時の制限 |
|---|---|---|---|---|
| 1 | AccountAddressRestriction（16720） | Address + Outgoing（16385） | 設定した全許可先 | 送金先を限定 |
| 2 | AccountOperationRestriction（17232） | TransactionType + Outgoing（16388） | `[17232]` | 制限変更操作のみ |
| 3 | AccountOperationRestriction（17232） | TransactionType + Outgoing（16388） | `[16724]` | 制限変更操作とTransfer |

Catapultの[自己ブロック禁止バリデータ](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/client/catapult/plugins/txes/restriction_account/src/validators/AccountOperationRestrictionNoSelfBlockingValidator.cpp)は、空の許可リストに制限変更操作以外を最初に追加することと、許可済みの制限変更操作を削除することを拒否します。そこでAddress制限を先に設定し、Operationを2件に分けています。[AddressInteractionValidator](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/client/catapult/plugins/txes/restriction_account/src/validators/AddressInteractionValidator.cpp)は自己宛てを例外にします。アプリ側では自己宛てを許可しません。

各件の署名後、送信前に実行ユーザーの `~/.config/symbol-wallet-mcp/wallet-state.json` にハッシュを順番に記録します。状態ファイルは0600で作成し、公開鍵、アドレス、ネットワーク、鍵名、許可先も保存します。DBは使用しません。今回の履歴検証に伴うファイル形式の変更はありません。正しい履歴を照会できる既存Walletでは、状態移行、鍵の再生成、制限の再設定は不要です。

#### 設定履歴の検証

`restrict` は再開時に保存済みの全件を、新規送信時には各件の確定直後にそのハッシュを使って[取引内容を検証](src/symbol_wallet/wallet.py)します。MCP起動前と `token` のACL更新・発行前にも同じ検証を3件すべてに行います。

1. `POST /transactionStatus` の `confirmed` はブロックへの収録を示します。このPoCでは収録高が先に取得した `GET /chain/info` の最新確定高以下になった時点で `finalized` と判定します。
2. [GET /transactions/confirmed/{hash}](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/openapi/spec/core/transaction/routes/getConfirmedTransaction.yml) で詳細を取得します。保存ハッシュとStatusのハッシュと `meta.hash`、Statusの高さと `meta.height` がそれぞれ一致することを確認します。前件の確定を待って次を送るため、起動時は `0 < 1件目の高さ < 2件目の高さ < 3件目の高さ ≤ 最新確定高` を要求します。
3. `signerPublicKey` はVault公開鍵、`network` はTestnet（152）、`version` は1、種類・フラグ・追加値は上表と完全一致し、`restrictionDeletions` は必ず `[]` です。許可先はBase32から48桁の16進表記に変換し、順序の違いだけを許容します。重複・Aliasは拒否します。3件目で追加できるのはTransferだけです。
4. 現在のAccount Restrictionも各署名前と設定完了時、起動時に別途照合します。正常起動時のSymbol REST通信は詳細GETが3回増えて計10回です。通常のTransferでは現在の制限を再取得し、設定履歴は再照会しません。

Account Restrictionの取得には一括照会API `POST /restrictions/account` を使い、`addresses` にWalletのBase32アドレスを1件だけ指定します。照会ごとに1回送信し、HTTP 200の `[]` だけを制限未設定と扱います。制限レコードがあるのに内部の `restrictions` が空の場合は、このPoCの方針で拒否します。404、その他の200以外の応答、不正なデータ、通信障害は取得失敗です。初回設定・設定途中・MCP起動・Transfer署名前のいずれでも処理を停止し、GETへのフォールバックや自動リトライは行いません。

レコードがある場合、このPoCでは[現行のCatapult実装](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/client/catapult/extensions/mongo/plugins/restriction_account/src/mappers/AccountRestrictionsMapper.cpp#L50-L59)が出力する `accountRestrictions.version` の整数 `1` のみをサポートします。欠落・未知のバージョン・型の不一致があれば、MCP起動、設定続行、トークン発行、Transfer署名を停止します。

管理CLIは毎回、専用ディレクトリ（0700）と通常ファイル `wallet-state.json.lock`（0600）が実効UIDの所有であることを確認します。存在しなければ作成します。リンク、FIFO、所有者や権限の不一致、ロック競合があれば、管理者トークンの入力前に停止します。既存の権限は自動修復しません。

- `init` の再実行は既存の鍵と状態を照合します。片方が失われた場合や許可先が変わった場合は停止します。Vaultボリュームと状態ファイルを保護してください。`docker compose down -v` は鍵の喪失につながります。
- `restrict` の確定待ちは15秒間隔で、1件あたり約30分で打ち切ります。履歴が不正、詳細が取得不能、または現在の制限が不一致なら、設定の続行・MCP起動・トークン発行を停止します。最後の1件を含めて確定後の詳細取得に失敗してもハッシュを残します。REST復旧後に管理者が上記の `restrict` コマンドを再実行すると、保存済み全件と現在の制限を検証してから未実施分だけを進めます。記録済みハッシュの自動削除・再署名・再送信はしません。
- 保存直後・送信直前の停止、永続的な未検出、失敗、状態喪失は自動修復しません。同一ノードの取引状態、期限、残高、制限とバックアップを管理者が確認してください。ハッシュ削除や再生成による再試行は行わないでください。

### 3. 実行用トークン発行とMCP接続

```sh
.venv/bin/python scripts/setup_wallet.py token
# 端末からstdioサーバー単体を起動する場合
.venv/bin/symbol-wallet-mcp
```

`token` は起動条件を検証してから専用ACLを設定します。[Vaultがポリシー名を小文字に正規化する](https://developer.hashicorp.com/vault/docs/updates/important-changes#resource-names-in-authorization-paths-use-lowercase)ため、英大文字を含まない鍵名には従来の `symbol-wallet-runtime-<key_name>` を使い、含む場合は `symbol-wallet-hex-` に元の鍵名全体のASCIIバイト列を小文字の16進数で付けます。変換するのはACLの識別名だけです。鍵自体やACL内のTransitパスは変わりません。

| Transit鍵名 | ACLポリシー名 |
|---|---|
| `symbol-agent` | `symbol-wallet-runtime-symbol-agent` |
| `Poc-Mixed` | `symbol-wallet-hex-506f632d4d69786564` |

発行結果のポリシー一覧が専用ACLの1件と完全一致した場合だけ、実行用トークンを `~/.config/symbol-wallet-mcp/runtime.token` にモード0600で保存します。TTLは最長1時間、更新不可です。期限切れ時は再発行してMCPを再起動します。MCPは `VAULT_TOKEN` が環境にある場合や自己照会できる広い権限のトークンを拒否します。

**大文字を含む既存Walletの復旧**　旧版で `Unexpected token privileges` が発生しても、既存Transit鍵の公開鍵とWallet Identityが一致し、設定取引3件の履歴・確定状態と現在のAccount Restrictionが正常なら、管理者は上記の `.venv/bin/python scripts/setup_wallet.py token` だけを再実行し、MCPを再起動してください。`init` の再実行、鍵の再生成・改名・ローテーション、制限の再設定、状態ファイルの手動編集は不要です。

MCPクライアントに起動させる場合は、次のコマンドを実際の絶対パスに変更します。stdio専用で待受ポートはありません。

```json
{
  "mcpServers": {
    "symbol-testnet": {
      "command": "/absolute/path/SymbolMPCPoC/.venv/bin/symbol-wallet-mcp"
    }
  }
}
```

## 既存Walletの手動移行

**互換性変更**として、`WALLET_CONFIG` と管理CLIの `--config` を廃止しました。環境変数は空でも起動を拒否します。MCPクライアント、親プロセスの環境、起動スクリプトから削除してください。Pythonの読み込みAPIは `Config.load()` です。

1. MCPと管理CLIを停止し、移行中はAgentからの操作も停止します。従来使っていた設定と同じディレクトリの `wallet-state.json` を確認します。管理者が既存設定を再確認し、上記の固定パスに配置します。
2. 実行ユーザーで旧状態ファイルのあるディレクトリに移動します。以下は旧ファイルを残し、バックアップと移行先に新規コピーを作る手順です。既存の保存先ディレクトリは本人所有の0700であること、リンクや追加ACLがないことを確認します。バックアップまたは移行先が既に存在する場合は上書きせず、どの状態が正しいかを確認してください。

```sh
(
  set -eu
  umask 077
  dir="$HOME/.config/symbol-wallet-mcp"
  dest="$dir/wallet-state.json"
  backup="$dir/wallet-state.json.bak"
  test -f wallet-state.json && test ! -L wallet-state.json || exit 1
  test ! -L "$dir"
  mkdir -p "$dir"
  test ! -e "$dest" && test ! -L "$dest" || exit 1
  test ! -e "$backup" && test ! -L "$backup" || exit 1
  set -C
  cat wallet-state.json > "$backup"
  cmp wallet-state.json "$backup"
  cat "$backup" > "$dest"
  cmp "$backup" "$dest"
  ls -ld "$dir" "$backup" "$dest"
)
```

3. 所有者が実行ユーザー、ディレクトリが0700、コピー2件が0600であることを確認します。`runtime.token` は同じ場所に残します。古いロックは移しません。自動移行はありません。
4. 既存Vaultを使ってMCPを起動し、`get_wallet_info` のアドレス・公開鍵を照合します。トークンの期限切れ時のみ `token` で再発行します。移行のために鍵を再生成したり、完了済みの制限を再送したりする必要はありません。

## ツールと送信状態

| ツール | 引数 | 応答 |
|---|---|---|
| `get_wallet_info` | なし | `address`, `public_key`, `network` |
| `get_balance` | なし | 例 `{"amount_atomic":"10001234","amount_xym":"10.001234"}` |
| `transfer` | `recipient`, `amount`（例 `"1.000001"`） | `hash`, `status` |
| `get_transaction_status` | `tx_hash`（16進64文字） | `hash`, `status`、確認済みなら `height`、失敗なら `code` |

`get_balance` と設定時の残高確認では、XYMを含む全Mosaicの[ID](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/openapi/spec/schemas/MosaicId.yml)を16桁のASCII 16進文字列、Amountをuint64の10進文字列として検証します。IDは大文字・小文字・混在を許可し、整数化後の重複を拒否します。全件が正常で配列が空、XYM未保有、またはXYMのAmountが0なら残高0を返します。取得失敗や不正な応答はエラーとして扱います。

`tools/list` の入力スキーマはクライアントが入力形式を確認するために使えます。上表の引数はすべて必須の文字列です。全4ツールで追加引数を禁止し、引数なしのツールには `{}` を渡します。

| 引数 | 入力条件 |
|---|---|
| `recipient` | 許可済みのSymbol Testnetアドレス。`T` で始まる大文字Base32の39文字。ハイフン、空白、Namespace Aliasは禁止 |
| `amount` | 0.000001 XYM以上の正の10進文字列。ASCII数字で整数部14桁、小数部6桁まで。指数、符号、余分な先頭ゼロ、空白、改行、JSON数値は禁止 |
| `tx_hash` | 元のTransaction Hash。ASCII 16進64文字。大文字・小文字・混在を許可し、`0x`、空白、改行は禁止 |

検証済みの設定値 `max_transfer_amount` は、1回あたりの上限として意図的に `transfer` の説明にXYM単位で表示します。許可済み宛先一覧、Vault情報や秘密情報は公開しません。スキーマを通過しても送金が許可されるとは限りません。Wallet CoreとPolicy Engineが実行時にネットワーク、アドレスのチェックサム、許可リスト、最小単位のuint64範囲、設定上限、Account Restrictionなどを検証し、送金可否を判定します。

取引はメッセージなしのTransfer V1、Testnet XYM（`72C0212E67A08BCE`）1種類です。手数料はサイズ×100最小単位、期限はSDKのネットワーク時刻から2時間、署名時の残り時間は1分以上2時間以下です。上限超過時は拒否します。ホストの時刻同期が必要です。

```mermaid
sequenceDiagram
    participant M as MCP
    participant W as Wallet
    participant R as Symbol REST
    participant V as Vault
    M->>W: recipient, amount
    W->>W: 30秒の期限を設定し、送金ロックを取得
    W->>R: node/info, network/properties
    W->>V: 鍵設定と公開鍵を照合
    W->>W: SDKでTransferを生成
    W->>R: POST /restrictions/account（Wallet 1件の制限照会）
    W->>W: 実取引、入力、制限を照合し、期限を確認
    W->>V: SDKのextract_signing_payload
    V-->>W: vault:v1 の署名
    W->>W: verify_transaction → attach_signature → hash_transaction
    W->>W: 残り時間を確認
    W->>R: PUT /transactions を1回
    R-->>W: HTTPステータスのみ確認して解放
    W-->>M: hash と announced または unknown
```

Symbol RESTの共通GETはHTTP 200のJSONオブジェクトだけを正常応答とし、Redirectを追跡しません。Transaction Statusは `POST /transactionStatus` に毎回1件のHashを指定して照会します。HTTP 200かつ空配列の場合だけ `not_found` を返します。HTTP 404を含む非200応答、不正な配列、複数件の応答、Hashの不一致は照会エラーです。

AnnounceはHTTP 202を受信した時点で `announced`（受付）とし、応答本文を待ちません。受付を確認できない通信障害や他のHTTP応答は `unknown` とします。**結果不明時は再送せず、元のハッシュを同じノードで照会してください。** 自動再送は行いません。未検出の `not_found` は未送信の証明にはなりません。`unconfirmed`、`confirmed`、`failed` を区別し、収録高が照会前に取得した `GET /chain/info` のlatestFinalizedBlock高以下なら `finalized` とします。失敗の記録はノードで消えることがあります。

### HTTP通信と処理期限

次の値はこのPoCの内部制限です。[共通HTTP処理](src/symbol_wallet/http_io.py) をSymbol RESTとVaultの両方に適用します。

| 対象 | 制限 |
|---|---|
| HTTPXの接続・接続プール待ち | 各5秒 |
| HTTPXの読み取り・書き込み | 各10秒 |
| HTTPリクエスト1回 | 合計10秒。プール待ちから接続、送信、ヘッダー、必要な本文の受信までを含み、チャンクごとに延長しません |
| 通信を伴うMCP Tool | 1呼び出し合計30秒。複数の通信と送金ロック待ちを含みます |
| 外部JSON応答 | 1件1 MiB（1,048,576バイト）まで |

- `Content-Length` があれば形式と上限を先に確認します。有無にかかわらず、ストリーミング受信中の累積量を確認し、上限を超えるチャンクはバッファに追加せず受信を打ち切ります。
- `Accept-Encoding: identity` を送ります。JSONは非圧縮UTF-8に限定し、圧縮応答や複数のContent-Encodingは展開前に拒否します。非圧縮応答を提供できないノードは利用できません。同じJSONオブジェクト内の重複キーは入れ子や配列内でも拒否します。非標準のNaN・Infinityも拒否します。
- Symbol RESTとVaultはクライアントごとに独立したCookieJarを使います。管理CLIも含め、正常・異常を問わず応答の `Set-Cookie` を保存せず、後続のリクエストにも送りません。Vaultの認証には引き続き `X-Vault-Token` を使います。
- `get_balance` と `get_transaction_status` はネットワーク検証後と結果の返却直前に同じ絶対期限を確認します。同期処理中に期限に達した場合も、正常結果を返しません。
- `get_balance`、`get_transaction_status`、`transfer` は非同期で通信します。通信待ち中に別の照会を実行できます。`get_wallet_info` は外部通信を行いません。管理CLIの確定待ちにはToolの30秒制限を適用せず、各照会の期限と1件あたり30分の上限を使います。
- 内部Python APIでは `await Wallet.create(...)` で検証済みWalletを取得し、通信処理を `await` します。MCPの4 Toolと入出力、設定・状態ファイルの形式は維持しています。正常な既存Walletの移行は不要です。

### 送金の排他制御とキャンセル

同一プロセス内の同じWalletインスタンスではTransferを1件ずつ処理します。期限はロック待ちの前から計測します。

| サーバーが検知した事象・処理段階 | 挙動 |
|---|---|
| ロック待ち、検証、署名要求前の内部タイムアウト | エラーを返し、署名・送信を開始しません |
| Vault署名応答待ち、署名検証、PUT開始前 | 内部タイムアウトや検証失敗で停止し、Announceしません |
| PUT開始後、HTTP 202の確認前 | 内部期限切れや通信障害では元のハッシュと `unknown` を返します |
| HTTP 202確認後 | 解放時の通信エラーでも確認済みの `announced` を維持します |
| 対象リクエストの `notifications/cancelled` を受信 | 実行中の処理の停止を試み、キャンセルが届いた時点から後続処理を抑止します |
| 入力ストリームのEOFでセッション切断を検知 | 実行中の処理をキャンセルし、HTTP応答やロックを解放します |
| クライアント側だけがタイムアウトし、通知も切断もない | サーバーは検知できず、署名・送信まで進む場合があります |

**クライアントのタイムアウトは送金失敗を意味しません。** タイムアウト、キャンセル、応答消失の後も送金が完了する可能性があります。MCP Python SDK 1.30.0 のインメモリ試験では、クライアントの応答待ちが切れた後もセッションを維持し、保留中の制限照会を解放すると署名とPUTが各1回実行されました。

**結果が不明なときは自動で再送金しないでください。** サーバーも自動再署名・再送信を行いません。

1. ハッシュがあれば、元のハッシュを `get_transaction_status` で照会してください。`not_found` でも未送信とは判断できません。
2. ハッシュを取得できなかった場合も未送信とは判断できません。管理者が送信元Walletの取引履歴で宛先・金額・時刻を照合してください。結果を確認できるまで再実行を保留し、再実行には必ず人間の確認を求めてください。

クライアント側では `transfer` の自動リトライを無効にし、タイムアウト時に対象IDを指定して[キャンセル通知](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/cancellation)を送れる構成を推奨します。応答待ちはサーバーの30秒より十分長く設定してください。60秒は設定例であり、[MCP仕様](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle#timeouts)の必須値や送金停止の保証値ではありません。

管理CLIで制限設定中に障害が起きた場合はAnnounce前に保存したハッシュを維持し、再開時に確定状況と内容を確認します。

## セキュリティモデルと限界

- [Config.load](src/symbol_wallet/policy.py) はOS管理下の `/etc` を信頼します。macOSで基点がリンクの場合も、専用ディレクトリと設定ファイル自体はリンクを拒否します。開いた両方の所有者がrootで、group・otherに書き込み権限がないことを検査し、検査済みの通常ファイルから読みます。POSIXモードだけでは追加ACLの影響を判定できません。管理者はmacOSの `ls -le`、Linuxの `getfacl` 等で、Agentに上書き・削除・置換権限がないことを確認してください。
- AgentとMCPは同じ非root UIDで動きます。Agentにsudo等の権限昇格手段を与えないでください。実行コード・Python環境・OS管理領域を信頼します。コードや環境の改ざんは保護対象外です。同一ユーザーは `wallet-state.json` を変更でき、`runtime.token` を読めます。
- 同じWalletの同一内容の古い正当な設定履歴への差し替えや、設定後に制限が変更されて元に戻った経緯は、保存した3件と現在の制限だけでは識別しきれません。単一RESTノードが一貫した虚偽応答を返した場合、履歴の真正性を独立に証明できません。
- Agentが任意コマンドを実行できる場合、Docker操作権限も脅威モデルに含めます。[Linuxのrootful Docker Engine](https://docs.docker.com/engine/install/linux-postinstall/)では、`docker` グループへの所属やデーモンソケットへのアクセスがroot相当の権限につながり得ます。実行ユーザーにはこれらを付与しないでください。[Rootless Docker](https://docs.docker.com/engine/security/rootless/)も選択肢ですが、このPoCとの互換性は未検証です。[macOSのDocker Desktop](https://docs.docker.com/desktop/setup/install/mac-permission-requirements/)は権限モデルが異なるため、個別に評価してください。
- [Vault Transit](https://developer.hashicorp.com/vault/api-docs/secret/transit)の公開鍵取得と署名だけを[ACL](https://developer.hashicorp.com/vault/docs/concepts/policies)で許可します。defaultポリシーは付けません。署名要求は `input` と `key_version="1"` に限定します。トークンの発行、鍵管理、制限設定、任意データ署名はMCPに公開しません。
- 旧版で権限照合に失敗しても、Vault側では発行に成功し、旧ACLと未保存のトークンが残っている場合があります。再発行しても旧トークンは直ちに失効せず、TTL満了まで有効な場合があります。CLIは旧ACLの削除や旧トークンの失効を自動で行いません。[ACLの更新は関連する利用者に直ちに反映されます](https://developer.hashicorp.com/vault/api-docs/system/policies#create-update-acl-policy)。特に大文字・小文字だけが異なる鍵では旧ACL名が重なり得るため、管理者が利用状況を確認してから必要な失効・整理を行ってください。
- **stdioでは同一OSユーザーの任意コマンド実行を完全に権限分離できません。** Transit自体はSymbolの内容を判定しません。Vault Tokenの直接利用によるPolicy迂回は今回の修正対象外です。許可された制限変更操作からオンチェーン制限も緩和され得るため、Account Restrictionは署名権限の侵害に対する完全に独立した防御にはなりません。
- Vaultはホストの127.0.0.1だけに公開します。コンテナ内部はHTTPです。Dockerネットワークに信頼できないコンテナを参加させないでください。ローカル端末、管理者、設定、状態ファイル、DockerとVaultを信頼します。本番用の鍵管理・復旧構成は対象外です。
- RESTはTLS検証あり、環境プロキシ不使用、リダイレクト追従なしです。SDKのTestnet識別子、Generation Hash Seed、epochと通貨IDを照合します。単一ノードを信頼するため、正常な形式で虚偽の残高や制限情報（例として `200 + []`）を返された場合、真偽を独立に検証できません。取得後のチェーン状態の変化や署名直後の制限変更も防げません。署名前の検証エラーや必要な情報の欠落時は停止します。
- キャンセル通知の到着と署名・送信は競合します。送信済みの署名要求はVault側で完了する場合があります。Announce済みの取引を通信キャンセルで取り消すことはできません。MCPクライアント切断やプロセス強制終了時はハッシュの返却を保証できません。
- asyncioの期限は協調的なキャンセルに基づきます。同期処理中などは停止が遅れる場合があります。本文の上限はプロセス全体のメモリ上限を保証しません。大量の同時Tool要求に対する包括的なDoS対策は対象外です。
- 送金ロックは同じWallet内で処理を直列化するだけです。同じ依頼の再実行を含め、重複送金を防止せず、複数プロセス間の排他制御も行いません。Tool説明の自動再実行禁止はAI Agentへの指示であり、操作を強制的に制限する機能はありません。
- 予算は1取引単位です。複数回の正当な呼び出しを合算しません。残高不足、ノードの必要手数料変更、相手側の制限等でも失敗し得ます。通常送金の永続台帳はなく、MCP応答前のプロセス停止時は利用者側で履歴確認が必要です。

## テスト

```sh
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked python -m pytest -q
# Dockerが必要。ランダムなループバックポートと一時ストレージを使用
RUN_VAULT_TESTS=1 uv run --locked python -m pytest -q
# DockerでLinuxの所有者・モードとH1再現条件を確認
RUN_OS_TESTS=1 uv run --locked python -m pytest -q -s tests/integration/test_os_permissions.py
```

通常は [単体テスト](tests/unit)、[MCPセッション](tests/integration/test_mcp.py)、[E2E手順のオフライン検証](tests/integration/test_e2e_harness.py) を実行します。[Vault結合テスト](tests/integration/test_vault.py) は明示指定時のみ実Vaultで鍵生成、署名、ACL、再実行、stdio子プロセスを検証します。Symbol RESTには模擬応答を使い、Testnetに送信しません。[HTTP期限試験](tests/unit/test_http_io.py) は127.0.0.1の一時ポートで小分けの遅延応答を受信し、期限切れと接続解放を確認します。

[OS権限テスト](tests/integration/test_os_permissions.py) はテスト専用イメージをビルドし、ホストマウントなし・ネットワーク無効のコンテナで [H1再現試験](tests/os_permissions.py) を実行します。ビルド時は依存取得に通信が必要です。非root UID 10001で設定変更を試み、前後に独立したMCP stdioプロセスを起動します。VaultとSymbol RESTは模擬応答です。通常の単体テストでは一時ファイルの所有者情報だけを差し替えます。

### 実Testnet E2E（手動でのみ実行）

許可先への送金と、許可外宛先に対するアドレス制限の拒否を管理者が確認する手順です。専用Walletに入金し、上記の `restrict --send-testnet` と `token` を完了させます。初期設定3件のFinalizedと制限の完全一致が前提です。許可先と許可外にはそれぞれ管理下の別の専用Testnetアカウントを使い、受取制限がないことを確認します。`blocked` の受信側には **Account Restrictionが一切ない** ことが必要です。

**制限が機能しない場合、`blocked` でも実際に送金されます。** コマンドは1回ずつ実行します。試験コードはMCPから呼び出せません。

```sh
.venv/bin/python tests/e2e_testnet.py allowed '<許可先>' --send-testnet
.venv/bin/python tests/e2e_testnet.py blocked '<許可外の宛先>' --send-testnet
```

- `allowed` はWallet Coreから0.000001 XYMを送り、Finalizedを確認します。
- `blocked` は自己宛先・許可先を除外し、副作用のない `Policy.check_input()` で `Recipient denied` を確認します。通常の `Wallet.transfer()` が許可外宛先を署名前に拒否することは[オフライン試験](tests/integration/test_mcp.py)で確認します。
- 署名前に送信側の制限が設定と完全一致し、受信側の照会がHTTP 200と空配列を返すことを確認します。確認できない場合は署名せず中止します。条件を満たしたときだけ、管理者向けコードが宛先ポリシーを通さず固定のTransfer V1（0.000001 XYM、メッセージなし）を1回署名・送信します。
- [Catapultの判定](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/client/catapult/plugins/txes/restriction_account/src/validators/AddressInteractionValidator.cpp#L49-L60)では送信側Outgoingと受信側Incomingのどちらが拒否しても同じコードです。コードだけでは原因を区別できないため、期待する拒否を取得した後に両者の制限を再照合します。

| `blocked` の結果 | 条件 |
|---|---|
| PASS | `failed` かつ `Failure_RestrictionAccount_Address_Interaction_Prohibited` で、送受信側の前後条件がすべて一致 |
| FAIL | 別の失敗コード、または予期しない `finalized`。後者では実送金の可能性を警告 |
| INCONCLUSIVE（判定保留） | 30分以内に状態が確定しない、状態を取得できない、事後の制限が不一致または取得不能 |

失敗・判定保留は非ゼロ終了です。どちらの試験でも受付結果と元ハッシュを状態照会前に出力します。`unknown` でも同じハッシュを照会します。結果不明時は自動で再実行せず、出力したハッシュを `get_transaction_status` で確認してください。

前後照合では、両照会の間だけ制限が変わって元に戻った場合（TOCTOU）や単一RESTノードの虚偽応答を識別できません。Transaction検証時点の制限状態や拒否原因を完全には特定できません。Operation Restrictionによるネットワーク拒否は試験対象外です。

## 実装根拠

Symbolの参照ソースは `symbol/symbol` の `b3222548d6` です。実際に使用するPython SDKはロックファイルの配布版です。

- [Account Restriction一括照会のOpenAPI](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/openapi/spec/plugins/restriction_account/routes/getAccountRestrictionsBatch.yml)、[POSTの配列応答](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/client/rest/src/routes/routeUtils.js#L280-L284)、[該当なしで空配列を返すDBテスト](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/client/rest/test/plugins/restrictions/RestrictionsDb_spec.js#L38-L50)
- [SymbolFacadeの署名対象・検証・ハッシュ](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/sdk/python/symbolchain/facade/SymbolFacade.py)、[SDKテスト](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/sdk/python/tests/facade/test_SymbolFacade.py)、[Network.TESTNET](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/sdk/python/symbolchain/symbol/Network.py)
- [Operation制限のテスト](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/client/catapult/plugins/txes/restriction_account/tests/validators/AccountOperationRestrictionNoSelfBlockingValidatorTests.cpp)、[REST OpenAPI](https://github.com/symbol/symbol/tree/b3222548d6c81e3d0fdb5942a1848f554f37075b/openapi/spec)、[XYM最小単位の公式例](https://github.com/symbol/symbol/blob/b3222548d6c81e3d0fdb5942a1848f554f37075b/mkdocs/snippets/devbook/transactions/transfer.py)
- [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)、[Vaultファイルストレージ](https://developer.hashicorp.com/vault/docs/configuration/storage/filesystem)、[Vaultトークン作成](https://developer.hashicorp.com/vault/docs/commands/token/create)
