---
agent: patch
---
A learned program the Behavior Tree runs on its own now passes the safety layer first. Reversible work runs as before; a program that would delete files or send something out is judged as the agent's own action, does not run unless allowed, and the reason is handed to the model.
<!-- zh -->
行为树自己调用的学来程序现在先过安全层。可逆的操作照旧运行；会删文件或往外发送的程序按 agent 自己的行为来判定，不被放行就不运行，原因交给模型处理。
