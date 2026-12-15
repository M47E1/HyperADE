# Pi RPC

Python 3.10+, stdlib and in-repo modules only. Install the Pi CLI separately; the adapter uses `pi --mode rpc` over stdio. Detection does not start Pi. A live thread reuses its native session; a later process uses the saved session path.

Steering and stop are native Pi commands. Confirm dialogs are exposed as approval events; other interactive dialogs are cancelled. Small images travel inline, other files as paths. The model list is populated from Pi after connecting.
