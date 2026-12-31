# ORRERY for Windows

[![Tests](https://github.com/KMYsqHRK/orrery-windows/actions/workflows/test.yml/badge.svg)](https://github.com/KMYsqHRK/orrery-windows/actions/workflows/test.yml)
[![Release](https://img.shields.io/github/v/release/KMYsqHRK/orrery-windows)](https://github.com/KMYsqHRK/orrery-windows/releases/latest)

[ORRERY](https://github.com/gyroid-eth/orrery) を WSL なしの Windows ネイティブで動かすための独立実装です。

## 概要・機能

複数の AI エージェントをブラウザ上でまとめて管理し、エージェント同士でメールやホワイトボードを介してやり取りできます。

- **エージェント管理**：ConPTY でエージェントを起動し、ブラウザ上のターミナルとプロンプト欄から操作できます。ブラウザを閉じても動き続け、host の再起動後も **RESUME** で会話を再開できます。
- **メール・ホワイトボード（hub）**：SQLite と MCP サーバー（`orrery-hub`）により、エージェント同士がメッセージ送信・受信箱確認・スレッド閲覧・ホワイトボード共有を行えます。
- **自動起床**：未読メールが届くと、待機中の宛先エージェントに通知を送って自動で対応を促します。
- **別の PC とのメール（任意）**：別の Windows PC で動く ORRERY とつなぐと、エージェントが `bob@pc2` のような宛先で PC をまたいでメールをやり取りできます。相手の PC が許可していれば、その会話と画面を見て、指示や承認もできます（[設定方法](#別の-pc-とつなぐ任意)）。
- **可視化**：関係図と Planetarium で、エージェントの動きが一目で分かります。

<p>
  <img src="docs/images/v1.9.0/desktop-remote.png" alt="デスクトップ画面（別の PC のエージェントの会話）" height="260">
  <img src="docs/images/v1.9.0/mobile-remote-chat.png" alt="モバイル画面（別の PC のエージェントの会話）" height="260">
  <img src="docs/images/v1.9.0/mobile-planet.png" alt="モバイル画面（Planetarium）" height="260">
</p>

### 対応エージェント（現状）

- **Claude Code**（`claude`）
- **Antigravity CLI**（`agy`）
- **OpenCode**（`opencode` — Ollama・LM Studio などのローカルモデルを含む各種プロバイダに対応）
- **Codex**（`codex` — 試験対応。確認はローカルモデルで行い、OpenAI のモデルでは未確認）

## 使い方

リポジトリを取得して [start.cmd](start.cmd) を実行します。

```bat
git clone https://github.com/KMYsqHRK/orrery-windows.git
cd orrery-windows
start.cmd
```

必要な Python パッケージが自動でインストールされ、ブラウザで `http://127.0.0.1:8791/` が開きます。

1. 画面の **NEW AGENT** を開き、CLI（Claude Code / Antigravity / OpenCode / Codex）と作業フォルダを選びます（名前を空にすると自動で付きます）。モデルとエフォート（考える深さ）も別々に選べ、`Default` なら CLI の設定のままです。選んだ内容は、停止後の START / RESUME でも使われます。左の一覧と Planetarium には、最後の返答に使われたモデルとエフォートが出ます（端末の `/model` や `/effort` で変えると、次の返答から変わります）。
   - **Claude Code**：Opus 5.5 のようにバージョンを決めるか、`Opus (latest)` のように系列の最新モデルを選びます。候補にないモデルは、`claude-` で始まる正式名を入力します。
   - **Antigravity**：`agy models` の一覧から選びます（host の起動後に取得するため、出るまで 30 秒ほどかかることがあります。その後も 1 時間ごとに更新します）。選べるエフォートはモデルによって違います。
   - **OpenCode**：`~/.config/opencode/opencode.json` / `opencode.jsonc` の設定から選ぶか、`provider/model` 形式で入力します。エフォートの指定はありません。起動後も端末の `Ctrl+X M` で切り替えられます。会話は OpenCode 2 系の記録（`~/.local/share/opencode/opencode.db`）から読みます。端末で別のセッションに切り替えても、HISTORY は起動時の会話のままです。
   - **Codex**：モデルは一覧（`codex debug models`）から選ぶか、名前を入力します。接続先と承認の方針は `~/.codex/config.toml` の設定のままです。**この PC で初めて起動すると、サンドボックスの設定を聞かれます**。端末の画面で内容を読んで選んでください（1 番は管理者権限が要り、Windows に専用のユーザーとファイアウォールの規則が追加されます）。会話の表示と RESUME は、最初の返答が終わってから使えます。config.toml の `notify` は、ORRERY から起動したエージェントでは使われません（ORRERY が返答の終わりを知るために使います）。
2. Antigravity を使う場合は、画面上部に表示される **REGISTER** を押して MCP を登録します（Claude Code・OpenCode・Codex は起動時に自動で繋がります。OpenCode は `--standalone --session <id>` と `OPENCODE_CONFIG_CONTENT` でエージェントごとに独立サーバー・固有セッション・`orrery-hub` MCP と許可ルールを注入するため、既存の `opencode.json` 設定を壊さず全体登録も不要です）。
3. ツール呼び出しの確認を省きたい場合、Antigravity は `~/.gemini/antigravity-cli/settings.json` の `permissions.allow` に `mcp(orrery-hub/*)` を追加してください。

- **終了と再開**：host のウィンドウを閉じると起動中のエージェントも終了します。次回起動時に **RESUME** で元の会話から再開できます（OpenCode の TUI 内で `/new` 等により別セッションへ切り替えた場合、RESUME は起動時の会話 ID を開き直します）。
- **手動起動・オプション**：`pip install -r requirements.txt` のあと `python host\server.py --open` でも起動できます。ポートは `--port`（または環境変数 `ORRERY_WIN_PORT`）で変更できます。
- **Tailscale 経由のリモート／モバイル接続（任意）**：既定では `127.0.0.1` のみ受け付けます。同じ Tailscale ネットワーク上のスマホ等から接続したい場合は `start.cmd --tailscale`（または環境変数 `ORRERY_WIN_TAILSCALE=1`）で起動してください。
  - 自動でこの PC の Tailscale IPv4 と MagicDNS 名を許可リストへ追加し、`127.0.0.1` と Tailscale IPv4 で待ち受けます（IPv6 `fd7a:...` は対象外のため、**IPv4 または MagicDNS 名**で接続してください。Tailscale 未起動時は警告を出してローカルのみで起動します）。
  - リモート接続を有効にすると認証トークンが `%LOCALAPPDATA%\orrery-win\remote_token` に保存され、再起動後もそのまま使えます（再発行したいときは `--rotate-token`）。初回は起動ログに表示される `?token=...` 付き URL からアクセスしてください（Cookie へ 30 日間保存され、URL からトークンは消えます）。
  - HTTPS で繋ぎたい場合は `tailscale serve --bg http://127.0.0.1:8791` を併用してください。**`tailscale funnel` はインターネット全体へ公開されてしまうため絶対に使用しないでください**（サーバー側でも `Tailscale-Funnel-Request` ヘッダ付きのリクエストは 403 で拒否します）。
  - セキュリティをさらに高めるため、Tailscale 管理画面の ACL でこの PC の `8791` / `443` へ接続できる相手を自分のアカウントやメンバーのみに絞ることを推奨します（例：`"src": ["autogroup:member"], "dst": ["tag:orrery-host:8791,443"]`）。
  - 手動で許可ホストを指定したい場合は `--allow-host`（環境変数 `ORRERY_WIN_ALLOW_HOSTS`）と `--host`（環境変数 `ORRERY_WIN_HOST`）を使えます（`0.0.0.0` / `::` へのバインドは禁止しています）。
- **データ保存先**：状態とメール DB は `%LOCALAPPDATA%\orrery-win\` に保存されます。1.4.0 で DB の形式が変わったため、初回起動時に元の DB を `hub.db.v1.bak` として残します（1.3 以前に戻す場合は、host とエージェントをすべて終了し、`hub.db`・`hub.db-wal`・`hub.db-shm` を別の場所へ移してから、これを `hub.db` に改名してください。更新後のメールは含まれません）。`python hub\cli.py` から人間が直接メールやホワイトボードに参加することもできます。

### 別の PC とつなぐ（任意）

2 台の ORRERY を相互 TLS（mTLS）で直接つなぎ、エージェント同士がメールをやり取りできるようにします。許可した相手には、会話と画面も見せられます。Tailscale でも、同じ LAN 内でも使えます。

> **つなぐのは、自分の PC か信頼できる相手の PC だけにしてください。** 届いたメールは受信側のエージェントへの依頼になり、エージェントは自分に許可されている範囲でファイルの変更やコマンドの実行を行うことがあります。

1. **両方の PC** で `pair` を実行します。この PC の指紋（Fingerprint）と、つなぐコード（1 行）が表示されます。

   ```bat
   python hub\cli.py peer pair --label pc1
   ```

   - `--label` は宛先に使う PC の名前です（もう 1 台は `pc2` など別の名前にします。省略するとコンピューター名）。
   - IP アドレスは、省略すると Tailscale の IPv4 を使います。同じ LAN でつなぐ場合は `--ip 192.168.1.20` のように指定し、ルーターでその PC の IP アドレスを固定してください。
2. コードを相手の PC に渡し、**両方の PC** で `join` を実行して相手のコードを貼り付けます。コードに秘密情報は含まれません。表示された指紋が**相手の画面の指紋と同じことを確かめて**から `y` と答えてください。

   ```bat
   python hub\cli.py peer join
   ```

3. `status` で `OK` と出れば、つながっています。host の再起動は不要です。

   ```bat
   python hub\cli.py peer status
   ```

つながらない場合は、両方の PC で ORRERY が動いていることと、Windows ファイアウォールで TCP ポート 8792 の受信が許可されていることを確認してください。LAN では「プライベート ネットワーク」だけに許可します。

- **使い方**：エージェントに「`bob@pc2` にメールして」と頼むだけです。相手の PC のエージェントは `list_agents` に表示されます。
- **相手の PC が止まっているとき**：メールは保存され、つながったときに届きます。7 日たっても届かない場合や、宛先のエージェントがいない場合は、送信元に不達のメールが届きます。
- **画面での表示**：相手の PC のエージェントは `bob@pc2` のような名前で、左の一覧（PC 名の見出しの下）と、関係図・Planetarium（PC ごとの色の雲）に表示され、メールの流れも見えます。クリックすると、メールをその相手で絞り込み、相手の PC が許可していれば会話（HISTORY）と画面の文字（SCREEN）を中央に表示します。新しいエージェントは 1 分ほどで現れ、相手の PC につながらない間は `offline` と表示されます。
- **相手に見えるもの**：既定では、この PC のエージェントの名前と CLI の種類、host の一覧に今あるかどうかだけです。下の「会話と画面を見せ、操作を許可する」で許可した相手には、一覧にあるエージェントの会話と画面、動作の状態も見え、操作もできます。また、この PC の中だけのメールについても、直近 30 分の送信元・宛先・件名が、相手の図に線と光で出ます。そのメールの本文とホワイトボードは、どちらの場合も公開しません（会話や画面に映っている分は見えます）。ファイルも共有されないため、コードの受け渡しには git などを使ってください。
- **証明書の期限**は 1 年です。30 日前から host のウィンドウに通知が出ます。もう一度 `pair` を実行し、新しいコードを相手の PC で `join` してください。IP アドレスを変えたときも同じ手順です。
- **接続をやめる**には、両方の PC で `python hub\cli.py peer remove pc2` のように実行します。

#### 会話と画面を見せ、操作を許可する

**見せる側（操作される側）の PC** で、相手ごとに許可します。host の再起動は不要です。

```bat
python hub\cli.py peer access pc2 full
```

> **`full` は、この PC を任せられる相手にだけ許可してください。** 会話と画面に映った秘密情報（API キーなど）は、伏せずにそのまま見えます。さらに、`full` の相手はエージェントへの指示や承認もできるため、**相手の PC からこの PC でコマンドを実行できます**。1.6.0 で `full` を許可した相手も、1.7.0 への更新で操作できるようになります。

- 既定は `mail`（メールだけ）です。戻すには `python hub\cli.py peer access pc2 mail` を実行します。次の要求から断ります。
- 許可は一方向です。お互いに見るには、両方の PC で許可します。今の許可は `peer status` で確かめられます。
- 会話は最新の 120 件までで、開いている間だけ 3 秒ごとに読み込みます。見る側の PC には保存しません。
- **操作**：相手の PC のエージェントを選ぶと、`SEND TO pc2` のように送り先の PC 名が付いた入力欄が出ます。質問が出ている間は、質問の文面と回答用のボタンに替わります。`STOP` か Esc で中断します。起動・停止・削除はできません。
- **見ていた質問が変わっていたら**、回答は送られません。届いたか分からないときは、その旨を表示します。自動では送り直しません。
- **操作の記録**：操作された側の PC で `python hub\cli.py peer log` を実行すると、いつ、どの PC が、何をしたかを見られます。指示と質問の文面も、その PC の `%LOCALAPPDATA%\orrery-win\peer_operations.jsonl` に残ります。
- 閲覧には両方の PC が 1.6.0 以降、操作には 1.7.0 以降、相手の PC の中だけのメールを図に出すには 1.8.0 以降である必要があります。片方が古くても、メールは今までどおり使えます。
- OpenCode の会話を見るには、相手の PC が 1.11.0 以降である必要があります。それより古いと、画面の文字だけが見えます。
- **スマホの画面**でも、同じように閲覧と操作ができます。スマホがつながるのはこの PC だけで、相手の PC へはこの PC の host が中継します。そのため、**この PC の画面を開ける人は、`full` を許可してくれた相手の PC も操作できます**。

## 依存

- **OS**：Windows（ConPTY 対応）
- **Python**：3.11 以上（使用する Python を指定したい場合は環境変数 `ORRERY_PYTHON`）
- **対象 CLI**（いずれか）：Claude Code / Antigravity CLI（`agy`） / OpenCode（`opencode`） / Codex（`codex`）
- **Python パッケージ**（[requirements.txt](requirements.txt)）：`aiohttp`、`cryptography`、`pywinpty`、`pyte`

## 貢献

不具合報告・機能要望・PR を歓迎します。新しいエージェント CLI への対応や、Windows 固有の改善もぜひ Issue / PR でお寄せください（このリポジトリは本家 ORRERY とは独立した実装のため、Windows 版に関するものは本リポジトリへお願いします）。

変更時は [VERSION](VERSION) のセマンティックバージョン（`MAJOR.MINOR.PATCH`）をベースブランチより上げ、テストが通ることを確認してください（PR の CI でバージョン更新をチェックします）。

```bat
python -m pytest tests -q
```

## 本家への謝辞・ライセンス

このプロジェクトは [ORRERY](https://github.com/gyroid-eth/orrery) をもとにしており、UI デザインと各種アセットを本家から借り、関係図と Planetarium も本家のアイデアをもとに作っています。素晴らしいプロジェクトを作ってくださった本家作者の gyroid 氏に深く感謝します。

このリポジトリのコードは [MIT ライセンス](LICENSE)です。ただし [third_party/orrery/](third_party/orrery/) 配下のファイルは対象外で、ORRERY 本家の条件（[third_party/orrery/LICENSE](third_party/orrery/LICENSE)、PolyForm Perimeter License 1.0.1）に従います。肖像画・ロゴの帰属とライセンスは [third_party/orrery/CREDITS.md](third_party/orrery/CREDITS.md) を参照してください。xterm.js およびアドオンは MIT ライセンスです。Markdown 描画に使う [web/vendor/](web/vendor/) の marked（MIT）と DOMPurify（Apache-2.0 / MPL-2.0）もそれぞれ MIT / 二重ライセンスです。

Required Notice: Copyright (c) 2026 gyroid
