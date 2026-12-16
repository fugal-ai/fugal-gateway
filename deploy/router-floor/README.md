# The router's safety floor: the labelled test set

`launch-holdout-floor-v1.jsonl` is the test set `fugal_gateway/router_floor.py` scores a new
head on before the in-process reload serves it (`FUGAL_GATEWAY_ROUTER_FLOOR`, with its sha256
in `FUGAL_GATEWAY_ROUTER_FLOOR_SHA256`). Off in `gateway-tdx-v2026.12.17a` (the head is pinned,
the follower does not run); baked into the image for Season 2.

- sha256 `b467f26e528f4279ef0128719cc451bca2cc720d397afdd48abfa8966003f7d5`, 300 questions.
- Source: the launch router's held-out benchmark questions (2026-12-16, RouterArena families;
  never trained on by the launch head), restricted to the 620 of the 2,601-question reduced
  holdout where all 9 menu entries have an OBSERVED label (no imputed cell; a cell refused on
  both providers counts as wrong, as the holdout scoring did), then 300 drawn at seed
  20261217. Labels are 1 when the graded score is >= 0.5.
- Bias, stated: the fully labelled subset leans to the questions where the pricier models were
  labelled (harder ones), so absolute accuracies here are lower than the headline holdout
  number. The floor only compares two heads on the same questions.
- Entries are the launch menu's ids (`openai/gpt-6.1-terra@low`, ...). A head that picks an
  entry with no label scores that question wrong: the subnet's menu must share ids with these
  labels (or the set must be relabelled) before the floor is turned on in Season 2.
- Built by a script (`make_floor_set.py`) from the launch router's training files, which are not in this repository.
