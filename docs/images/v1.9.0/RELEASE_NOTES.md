<!-- v1.9.0 リリースノートの下書き。画像の URL は、この画像を含むコミットに v1.9.0 タグを付けて push すると有効になります。 -->
ORRERY for Windows `v1.9.0` リリースです（`v1.3.2` 以降の変更をまとめて含んでいます）。

![PC をまたいで、エージェントが協力する](https://raw.githubusercontent.com/KMYsqHRK/orrery-windows/v1.9.0/docs/images/v1.9.0/hero.png)

## 目玉：PC 間通信

2 台以上の Windows PC の ORRERY を相互 TLS（mTLS）で直接つなぎ、エージェント同士が PC をまたいで協力できるようになりました。Tailscale でも、同じ LAN 内でも使えます。

- **PC をまたぐメール** (#32)：`bob@pc2` のような宛先でメールを送受信できます。相手の PC が止まっている間のメールは保存し、つながったときに届けます。
- **会話と画面の閲覧** (#38)：許可してくれた PC のエージェントの会話と画面を、手元の画面で見られます。
- **指示・回答・中断** (#39)：同じ画面から、指示の送信、確認への回答、中断ができます。見ていた質問が変わっていたら回答は送りません。操作は、操作された側の PC に記録します。
- **スマホからも**：別の PC のエージェントの閲覧と操作が、スマホの画面でもできます。スマホは手元の PC につなぐだけで、相手の PC へは手元の PC の host が中継します。
- **相手の PC の中のメールも図に表示** (#41)：許可してくれた PC の中だけのメールも、関係図と Planetarium に線と光で出ます。

![別の PC のエージェントの質問に答える](https://raw.githubusercontent.com/KMYsqHRK/orrery-windows/v1.9.0/docs/images/v1.9.0/desktop-answer.png)

<p>
  <img src="https://raw.githubusercontent.com/KMYsqHRK/orrery-windows/v1.9.0/docs/images/v1.9.0/mobile-agents.png" alt="スマホ：PC ごとのエージェント一覧" width="24%">
  <img src="https://raw.githubusercontent.com/KMYsqHRK/orrery-windows/v1.9.0/docs/images/v1.9.0/mobile-remote-chat.png" alt="スマホ：別の PC のエージェントの会話" width="24%">
  <img src="https://raw.githubusercontent.com/KMYsqHRK/orrery-windows/v1.9.0/docs/images/v1.9.0/mobile-remote-answer.png" alt="スマホ：別の PC のエージェントの質問に答える" width="24%">
  <img src="https://raw.githubusercontent.com/KMYsqHRK/orrery-windows/v1.9.0/docs/images/v1.9.0/mobile-planet.png" alt="スマホ：Planetarium" width="24%">
</p>

つなぎ方は [README の「別の PC とつなぐ」](https://github.com/KMYsqHRK/orrery-windows/blob/v1.9.0/README.md#別の-pc-とつなぐ任意)を見てください。

> **つなぐのは、自分の PC か信頼できる相手の PC だけにしてください。** 既定の許可は「メールだけ」です。`full` を許可すると、相手はその PC の会話と画面を見て、エージェントを通じてコマンドを実行できます。また、手元の PC の画面を開ける人は、`full` を許可してくれた相手の PC も操作できます。

## 関係図と Planetarium (#35, #36)

![Planetarium](https://raw.githubusercontent.com/KMYsqHRK/orrery-windows/v1.9.0/docs/images/v1.9.0/planetarium.png)

- エージェントが PC ごとの色の雲に集まり、メールが光になって飛びます。つまんで動かしたり、Planetarium を拡大・縮小したりできます。
- スマホでは、下のメニューの「PLANET」から開けます。
- 右バーの関係図の高さを変えられます。

## モデルとエフォートの選択 (#37)

- Claude Code と Antigravity でも、作成時にモデルとエフォート（考える深さ）を選べます。
- 最後の返答に使われたモデルとエフォートを、一覧と Planetarium に表示します。
- NEW AGENT の画面を新しくしました。

## その他

- 画面の文言を英語にそろえました (#38)。

## 更新時の注意

- **host の再起動が必要です。**
- 初回起動時に `hub.db` を新しい形式へ移行します。**移行後の DB は 1.3.2 以前では開けません。** 元の DB は `hub.db.v1.bak` に残ります。戻し方は README を見てください。
- 依存パッケージに `cryptography` が加わりました。`start.cmd` が自動でインストールします。
- PC 間のすべての機能を使うには、両方の PC を更新してください。

画像のエージェントの会話とメールは、説明用の架空のものです。

**Full Changelog**: https://github.com/KMYsqHRK/orrery-windows/compare/v1.3.2...v1.9.0
