# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Nguyễn Ngọc Toàn · MSSV: 2A202603405 · Máy đo: AMD Ryzen 5 5600H (6 lõi / 12 luồng), Windows 11 Home 10.0.26300, Python 3.14.10

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

> Ghi chú: các dòng "Số liệu" bên dưới là số đọc từ `results/`; phần "Lập luận" giải thích các số đó (xem mục "Ghi chú dùng AI" ở cuối).

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn và lý do tách TTFT/TPOT:

- Số liệu: SLO `ttft_p95_ms = 800`, `availability = 0.99`, `window_days = 30` (`submission/slo.json`). Baseline: TTFT p50/p95/p99 = 126.3 / 173.5 / 262.4 ms; TPOT p50/p95 = 8.37 / 8.5 ms (`results/baseline.json` → `ttft_ms`, `tpot_ms`).
- Lập luận:
  - SLI độ trễ: **TTFT p95** của request 200. Câu trả lời được stream nên người dùng cảm nhận độ phản hồi ở token đầu tiên. Dùng p95 vì trung bình che mất đuôi (p50 126.3 ms nhưng p99 262.4 ms). SLI khả dụng: tỉ lệ request trả 200, SLO 99%/30 ngày.
  - Tách TTFT/TPOT vì hai số do hai cơ chế khác nhau gây ra. TTFT gồm xếp hàng chờ slot, prefill và retry, nên tăng vọt khi quá tải hoặc khi chờ `retry-after` (B3, D1). TPOT là tốc độ decode, gần như cố định (p50 8.37, p95 8.5 ms). Gộp thành tổng latency thì SLI phụ thuộc độ dài câu trả lời và cảnh báo sẽ bắn sai với câu dài.
  - 800 ms có biên ~4.6 lần so với baseline p95 173.5 ms: đủ cho một lần retry có backoff (cap 0.5 s), vẫn đủ chặt để bắt được hàng đợi khi quá tải.

**A2.** p95 TTFT tự tính và so với `results/baseline.json`:

- Số liệu: `results/baseline.json` → `ttft_ms.p95` = 173.5 ms, `requests` = 137. Dữ liệu thô để tự tính: field `ttft_ms` của từng dòng trong `results/baseline.requests.jsonl` (lọc `status == 200`).
- Kết quả tự tính và cách tính percentile: lọc 137/137 dòng `status == 200`, sắp xếp tăng dần `ttft_ms`, lấy phần tử chỉ số `int(0.95 × 137) = int(130.15) = 130` (đếm từ 0, tức giá trị thứ 131) = **173.5 ms**, khớp `ttft_ms.p95` trong `results/baseline.json`. Cùng cách với `pct()` trong `vlab/gateway.py` (nearest-rank, không nội suy); nếu nội suy tuyến tính (`statistics.quantiles(..., method='inclusive')`) thì ra 172.94 ms, lệch 0.56 ms.

**A3.** Error budget 30 ngày (phút, số request lỗi ở 300 req/phút):

- Đầu vào: `availability = 0.99`, `window_days = 30` (`submission/slo.json`), tải 300 req/phút (đề bài).
- Phép tính và kết quả:
  - Thời gian: 30 × 24 × 60 = 43 200 phút; budget = (1 − 0.99) × 43 200 = **432 phút** (7.2 giờ) được phép lỗi.
  - Số request: 300 × 43 200 = 12 960 000 request/30 ngày; budget = 0.01 × 12 960 000 = **129 600 request lỗi**.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook:


| Thay đổi                                                                 | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
| ------------------------------------------------------------------------ | --------------------------- | --------------------------- | ------------------------------ |
| starter (`results/before/chaos.json`)                                    | 0.7681 / 153.9 ms / 1.0     | 0.0 / null / 1.0            | 0.8519 / 177.2 ms / 1.0        |
| + retry + backoff (`results/b_retry/chaos.json`)                         | 1.0 / 277.6 ms / 1.29       | 0.0 / null / 3.0            | 0.9136 / 1163.9 ms / 1.284     |
| + circuit breaker (`results/b_breaker/chaos.json`)                       | 1.0 / 292.2 ms / 1.29       | 0.0 / null / 0.304          | 0.9259 / 2109.5 ms / 1.296     |
| + fallback = policy cuối (`results/chaos.json`)                          | 1.0 / 235.6 ms / 1.29       | 1.0 / 249.7 ms / 1.304      | 0.9136 / 2149.0 ms / 1.395     |


Các dòng cộng dồn từng hook. Hai dòng giữa chạy `lab.py chaos --policy <bản sao> --out results/b_<tên>`, bản sao chỉ khác CONFIG: `b_retry` tắt fallback và breaker (`breaker_failure_threshold = 10**9`), `b_breaker` chỉ tắt fallback.


**B2.** Status được retry và lý do:

- Số liệu: `is_retryable` trả True cho 429, 500, 502, 503, 504 (`submission/policy.py`). Errors: amp 1.0 → 1.29, success 0.7681 → 1.0 (`results/before/chaos.json`, `results/chaos.json` → `scenarios.errors`).
- Lập luận:
  - Chỉ retry lỗi **tạm thời**, tức là gửi lại có thể thành công: 429, 503 (quá tải), 500/502 (lỗi server), 504 (timeout). 4xx khác (sai request/key/model) gửi lại vẫn sai, retry chỉ thêm tải.
  - Ở `errors`, starter có ~23% lỗi (success 0.7681). Với p ≈ 0.23 và 3 lần thử: thất bại cả 3 lần ≈ 1.2%, số lần gọi kỳ vọng ≈ 1 + 0.23 + 0.23² ≈ 1.28, khớp với amp 1.29 đo được trong sai số.
  - Giá phải trả là amplification: ở `outage`, retry không cứu được gì mà amp lên 3.0 (`b_retry`). Breaker kéo amp xuống 0.304, còn fallback đưa success từ 0 lên 1.0. Full jitter tránh retry storm.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`:

- Số liệu: ratelimit p95 TTFT 177.2 → 2149.0 ms, p99 335.3 → 4069.6 ms, success 0.8519 → 0.9136, `good_rate` 0.8148, amp 1.395 (`results/before/chaos.json`, `results/chaos.json` → `scenarios.ratelimit`). Lưu ý p95 2149 ms &gt; SLO 800 ms.
- Lập luận:
  - Provider trả 429 kèm `retry-after` làm tròn lên tối thiểu 1 s (`vlab/provider.py`). `backoff_delay` cho `retry-after` thắng cap 0.5 s, vì retry sớm hơn chỉ nhận thêm một 429. Hệ quả: request nào phải retry sau 429 cũng chờ ≥ 1 s trước token đầu tiên, nên p95 TTFT tăng 177.2 → 2149.0 ms và p99 lên 4069.6 ms (có request chờ nhiều lần).
  - Được: success 0.8519 → 0.9136. Mất: **`good_rate` giảm 0.8519 → 0.8148**. Starter không retry nên mọi request 200 đều nhanh (good = success); policy cuối cứu thêm request nhưng làm mất nhiều request đạt SLO hơn số cứu được. Có ba lý do. (1) Quota ITPM là bucket chung của key: lượt retry ăn token của request mới, đẩy request mới vào 429 và retry tiếp (amp 1.395, 113 lượt gọi provider cho 81 request). (2) 429 được `br.record(False)` tính là thất bại nên mở breaker: 3 request trả 429 với `reason = breaker_open` (`attempts = 3` trong `results/chaos-ratelimit.requests.jsonl`) đã thử `main-large` 3 lần, rồi bị chặn ở bước fallback vì breaker của `fallback-small` đã mở bởi chính các lỗi 429 trước đó. (3) Request chờ `retry-after` giữ chỗ trong gateway lâu, đẩy `inflight` lên ngưỡng shed: 2 request bị 503 `shed` với `attempts = 0`.
  - Fallback không giúp được: quota tính theo **API key**, không theo model (`Provider.bucket(api_key)` trong `vlab/provider.py`), nên `fallback-small` cũng nhận 429 với cùng key. 2 request được fallback phục vụ trong `ratelimit` đều mất 6 lần thử (`attempts = 6`).
  - Kết luận: với SLO tính theo good_rate, retry 429 trong phạm vi một key là lỗ ròng. 429 là vấn đề **quota**, retry không giải quyết được. Hướng sửa đúng: không retry khi `retry-after` lớn hơn ngân sách TTFT còn lại (trả 429 ngay cho client), không tính 429 vào breaker (provider vẫn sống), và tăng quota / chia tải qua nhiều key.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`:

- Số liệu: `tenant_rate_per_s = 9.0`, `tenant_burst = 15`, `max_inflight = 12` (`submission/policy.py` → `CONFIG`). `main-large` có 6 decode slot (`vlab/provider.py`).
- Lập luận:
  - Trần năng lực ≈ 6 / 0.376 ≈ 16 req/s (D2). `tenant_rate_per_s = 9` lớn hơn tải cao nhất của một tenant bình thường (shop 8 req/s) nhưng đủ nhỏ để khi noisy spam vẫn còn 16 − 9 ≈ 7 req/s cho shop 5 req/s. Số đo xác nhận: noisy được 97 request 200 trong 10 s ≈ rate 9 cộng burst.
  - `tenant_burst = 15` (~1.7 s tải) hấp thụ các cụm Poisson của tenant bình thường mà không trả 429 oan, nhưng không đủ để noisy chiếm hết slot.
  - `max_inflight = 12` = 6 đang decode + 6 đang chờ: request thứ 12 chờ khoảng một vòng phục vụ (~0.376 s) cộng TTFT, vẫn dưới 800 ms; từ request thứ 13 thì gần như chắc chắn trễ SLO.

**C2.** 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau:


|                                  | trước (`results/before/fairness.json`) | sau (`results/fairness.json`) |
| -------------------------------- | -------------------------------------- | ----------------------------- |
| shop: success / good / p95 TTFT  | 1.0 / 0.1111 / 9840.4 ms               | 0.9444 / 0.9444 / 352.6 ms    |
| shop: status                     | 200: 36                                | 200: 34, 503: 2               |
| noisy: success / good / p95 TTFT | 0.9049 / 0.0623 / 9813.9 ms            | 0.318 / 0.318 / 455.3 ms      |
| noisy: status                    | 200: 276, 429: 28, 504: 1              | 200: 97, 503: 7, 429: 201     |


- Lập luận:
  - Trước: gateway nhận hết, hai tenant chung một hàng đợi trước 6 slot. Shop success 1.0 nhưng good chỉ 0.1111 (p95 9840 ms). Trả lời sau 10 s thì với khách chẳng khác gì lỗi, và noisy kéo shop chết theo.
  - Sau: bucket chặn noisy ở cổng (429: 201), shed ở `inflight ≥ 12` trả 503 ngay cho phần vượt. Shop good 0.1111 → 0.9444, p95 → 352.6 ms. Noisy chỉ còn success 0.318, nhưng mọi request được phục vụ đều đạt SLO, và request bị từ chối nhận câu trả lời trong vài ms thay vì chờ 10 s.
  - 503 sớm tốt hơn xếp hàng vì request vượt năng lực thì đằng nào cũng trễ SLO. Xếp hàng không tăng goodput, chỉ làm mọi request trễ theo và giữ thread/kết nối. Fail fast để client tự quyết định: retry có backoff, hoặc báo người dùng.
  - Chưa tốt: shop vẫn bị shed 2 request vì ngưỡng shed tính trên `inflight` toàn cục, không theo tenant. Hướng sửa là giới hạn inflight riêng cho từng tenant.

**C3.** Token bucket khi có nhiều replica và bản production:

- Bucket nằm trong bộ nhớ từng process, nên với N replica, giới hạn thực của một tenant thành N × 9 req/s. Chia `rate/N` thì sai khi LB chia lệch hoặc autoscale đổi N; sticky routing thì tạo hot spot.
- Production: bucket tập trung (Redis + Lua/GCRA, tốn ~1 RTT mỗi request, fail-open khi Redis lỗi), giới hạn theo **token** thay vì số request (ITPM tính theo token), trả 429 kèm `retry-after`.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước và sau, goodput theo offered:

- Số liệu: `first_step_below_slo_rps` 20 (trước) → 16 (sau); `max_goodput_rps` 17.5 → 17.0 (`results/before/ramp_meta.json`, `results/ramp_meta.json`).
- Trước (`results/before/ramp.csv`) và sau (`results/ramp.csv`):


| offered | success trước | good trước | goodput trước | p95 TTFT trước (ms) | success sau | good sau | goodput sau | p95 TTFT sau (ms) |
| ------- | ------------- | ---------- | ------------- | ------------------- | ----------- | -------- | ----------- | ----------------- |
| 4       | 1.0           | 1.0        | 3.5           | 152.2               | 1.0         | 1.0      | 3.5         | 154.2             |
| 8       | 1.0           | 1.0        | 6.33          | 187.2               | 1.0         | 1.0      | 6.33        | 187.4             |
| 12      | 1.0           | 1.0        | 11.83         | 376.4               | 1.0         | 1.0      | 11.83       | 396.4             |
| 16      | 1.0           | 1.0        | 17.5          | 687.0               | 0.9619      | 0.9619   | 16.83       | 453.6             |
| 20      | 1.0           | 0.4224     | 8.17          | 1382.3              | 0.8448      | 0.8448   | 16.33       | 502.6             |
| 24      | 1.0           | 0.3103     | 7.5           | 2986.2              | 0.7034      | 0.7034   | 17.0        | 483.5             |
| 28      | 1.0           | 0.113      | 3.33          | 4909.5              | 0.5706      | 0.5706   | 16.83       | 507.0             |


- Lập luận (vì sao đầu gối lùi từ 20 về 16 dù p95 vẫn &lt; 800 ms):
  - "Đầu gối" ở đây là bước đầu tiên có `good_rate` < 0.99. Một request bị shed (503) tính là không good, giống hệt một request 200 trễ SLO.
  - Trước: không shed, ở 16 req/s p95 687 ms vẫn sát dưới 800 nên good 1.0. Từ 20 req/s hàng đợi tăng không giới hạn (p95 1382 → 4909 ms), goodput **sụp** từ 17.5 xuống 3.33 req/s: hệ thống vẫn chạy hết công suất nhưng phục vụ toàn request đã trễ (congestion collapse).
  - Sau: `max_inflight = 12` bắt đầu shed từ 16 req/s (offered 16 ≈ đúng trần ~16 req/s, dao động Poisson đẩy inflight lên 12). Ramp chia tải `rps/3` cho mỗi key (`lab.py`): ở bậc 16, mỗi tenant 5.33 req/s < 9 nên request mất là do shed. Ở bậc 28, mỗi tenant 9.33 req/s > 9 nên bucket có thể trả 429, nhưng phần vượt trong 6 s chỉ ≈ 2 request, nằm trong burst 15 (`ramp.csv` không tách mã lỗi nên không xác nhận được). 3.8% request nhận 503 nên good 0.9619 < 0.99, đầu gối "lùi" về 16 dù p95 chỉ 453.6 ms. Shedding đổi request trễ thành request lỗi nhanh, nên đầu gối đo bằng good_rate xuất hiện sớm hơn.
  - Đổi lại, goodput giữ 16.3–17.0 req/s từ 16 đến 28 req/s, p95 ≤ 507 ms: quá tải có kiểm soát thay vì sụp đổ. Chịu mất vài % ở sát trần để không mất ~80% khi vượt trần. Nới `max_inflight` sẽ đẩy đầu gối lên cao hơn, đổi lại p95 tăng.

**D2.** Kiểm Little's law:

- Đầu vào: `main-large` 6 slot, base TTFT 0.12 s, 0.008 s/token (`vlab/provider.py`); `output_tokens` = 32, `total_ms` ở baseline: trung bình 389.5 ms, min 348.7 ms, max 570.9 ms trên 137 request `status == 200` (`results/baseline.requests.jsonl`).
- Phép tính L = λ·W và so với `max_goodput_rps`:
  - W lý thuyết cho một request = 0.12 + 32 × 0.008 = 0.376 s (W đo được: `total_ms` trung bình 389.5 ms ở baseline).
  - L tối đa = 6 slot ⇒ λ_max = L / W = 6 / 0.376 ≈ **15.96 req/s** (theo W đo: 6 / 0.3895 ≈ 15.4 req/s).
  - So với `max_goodput_rps` = 17.0 (`results/ramp_meta.json`): lệch ≈ +1 req/s (~6%) so với trần Little's law. Giải thích chênh lệch:
    1. Provider chỉ `sleep(tpot)` từ token thứ 2 (`if i:` trong `vlab/provider.py`), nên slot bị giữ 0.12 + 31 × 0.008 = 0.368 s ⇒ 6 / 0.368 ≈ 16.3 req/s. `total_ms` đo ở client còn cộng overhead nằm ngoài slot.
    2. `goodput = good_rate × requests / 6` (`lab.py`): tử số đếm cả request hoàn tất sau giây thứ 6 (hàng đợi xả nốt), nên goodput hơi bị thổi lên.
    3. Dao động: mỗi bước ramp chỉ 6 s, TTFT ngẫu nhiên trong [0.7, 1.3] × 0.12 s, và tải Poisson nên số request mỗi bước lệch quanh trung bình. Sai số ±1 req/s trên mẫu ~100 request là bình thường.
  - Kết luận: max goodput 17.0 nằm trong sai số của trần Little's law ~16 req/s. Little's law là công cụ đúng để dự đoán trần năng lực.

**D3.** Số replica cho 60 req/s và giả định:

- Năng lực một replica (một gateway + một backend `main-large` 6 slot): trần lý thuyết ~16 req/s (D2), nhưng không nên chạy sát trần. Từ `results/ramp.csv`, bước cao nhất còn đạt SLO đầy đủ (good 1.0, p95 396.4 ms) là **12 req/s**; ở 16 req/s đã bắt đầu shed (good 0.9619). Lấy 12 req/s/replica làm năng lực thiết kế (~75% trần Little's law), chừa đệm cho dao động Poisson và đuôi latency.
- Số replica: 60 / 12 = **5 replica** để phục vụ tải. Cộng **N+1 = 6 replica** để khi một replica chết hoặc đang deploy, 5 replica còn lại vẫn gánh đủ 60 req/s mà không vượt SLO.
- Giả định:
  - Mỗi replica có decode slot riêng (thêm replica = thêm năng lực GPU/provider thực). Nếu chỉ nhân gateway mà vẫn dùng chung 6 slot của một provider thì thêm replica không tăng năng lực chút nào: trần vẫn là ~16 req/s.
  - Phân phối request giống lab: 32 token output, TTFT ~0.12 s. Câu trả lời dài hơn thì W tăng và năng lực mỗi replica giảm theo tỉ lệ (Little's law).
  - Load balancer chia đều, và token bucket đã được làm tập trung (C3), nếu không giới hạn tenant sẽ bị nhân 6.
  - Quota ITPM: mỗi request lab có 72 input token (`input_tokens` trong `results/chaos-ratelimit.requests.jsonl`). 72 × 60 req/s × 60 s = 259 200 token/phút, trong khi quota là 60 000 token/phút mỗi key (`ITPM_PER_KEY`, `vlab/provider.py`) ⇒ cần ≥ ⌈4.32⌉ = **5 key** (mỗi key 12 req/s × 72 × 60 = 51 840 token/phút, dùng 86% quota). Nếu chỉ dùng 3 key theo tenant thì mỗi key chịu 20 req/s = 86 400 token/phút > 60 000 và sẽ gặp 429 như kịch bản `ratelimit`, dù slot còn trống.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule:


| rule           | severity | long / short (phút) | burn | % budget 30 ngày tiêu trong long window |
| -------------- | -------- | ------------------- | ---- | --------------------------------------- |
| page-fast      | page     | 60 / 5              | 14.4 | 14.4 × 60 / 43 200 = **2%** |
| page-slow      | page     | 360 / 30            | 6    | 6 × 360 / 43 200 = **5%** |
| ticket-chronic | ticket   | 1440 / 120          | 1    | 1 × 1440 / 43 200 = **3.33%** |


Kết quả replay (`results/alerts.json` so với `results/before/alerts.json`):


| sự cố       | expected | trước             | sau                          |
| ----------- | -------- | ----------------- | ---------------------------- |
| fast\_burn  | page     | page 0 phút       | page 34 phút, ticket 36 phút |
| slow\_burn  | page     | page 0 phút       | page 273 phút                |
| blip        | none     | page (sai)        | không bắn                    |
| chronic     | ticket   | page 4 phút (sai) | ticket 843 phút              |
| noise pages |          | 5                 | 0                            |


- Lập luận:
  - Burn rate = tỉ lệ lỗi / 0.01. Mỗi ngưỡng trả lời câu hỏi "tiêu bao nhiêu % budget thì đáng đánh thức người". 14.4× trong 1 giờ = 2% budget (giữ tốc độ đó thì hết budget sau ~2 ngày) ⇒ page. 6× trong 6 giờ = 5% (hết sau 5 ngày) ⇒ page. 1× trong 24 giờ ⇒ ticket, vì ở tốc độ này budget vừa hết đúng sau 30 ngày.
  - Cửa sổ dài lọc lỗi ngắn: lỗi phải kéo dài mới đẩy được trung bình lên ngưỡng. Cửa sổ ngắn (~1/12) giúp cảnh báo tự tắt ngay khi sự cố hết.
  - Kiểm theo replay: `fast_burn` burn 25 ⇒ 25·t/60 > 14.4 khi t ≈ 34.6 phút (page phút 34). `slow_burn` burn 8 ⇒ 8·t/360 > 6 khi t ≈ 270 phút (page phút 273). `blip` burn 30 trong 3 phút ⇒ trung bình 60 phút chỉ 1.5 < 14.4, không bắn. `chronic` burn 2 < 6 nên chỉ ra ticket. Noise pages 5 → 0.
  - Giá phải trả: page `fast_burn` sau 34 phút. Muốn page sớm hơn thì thêm luật cửa sổ ngắn hơn cho burn rất cao, đổi lại tăng rủi ro page vì blip.

**E2.** Runbook cảnh báo page nhanh (`page-fast`: burn ≥ 14.4 ở cả 60 phút và 5 phút):

1. **Xác nhận (≤ 5 phút).** Ack page, xem tỉ lệ lỗi và TTFT p95 5 phút gần nhất, tách theo `status`/`reason`, model, tenant.
2. **Khoanh vùng theo mã lỗi.**
   - 503 provider / `breaker_open` trên `main-large`: provider lỗi. Xác nhận fallback đang nhận tải (`fallback_share` tăng); nếu không thì chuyển primary sang model dự phòng.
   - 429 `provider_429`: hết quota ITPM của key. Tìm tenant tiêu nhiều token nhất, hạ hạn mức của tenant đó, xin thêm quota/key (fallback không giúp vì quota tính theo key, B3).
   - 503 `shed` + TTFT tăng: quá tải. So tải đến với trần ~16 req/s/replica, scale out, tìm tenant tăng đột biến.
   - 504: provider chậm. Giảm `request_timeout_s` để fail nhanh, để fallback tiếp quản.
3. **Giảm thiểu trước, tìm nguyên nhân sau:** rollback deploy gần nhất nếu sự cố bắt đầu ngay sau deploy, chuyển fallback, chặn tenant gây tải, scale out.
4. **Thông báo** mỗi 15–30 phút; quá 30 phút chưa giảm được burn thì escalate.
5. **Đóng** khi burn 5 phút < 1 ổn định ≥ 30 phút; mở postmortem nếu sự cố tiêu > 2% budget.

**E3.** Postmortem sự cố `fast_burn` (≤ 1 trang):

- Dữ kiện (`results/alerts.json` → `incidents.fast_burn`): bắt đầu phút 7800, kéo dài 60 phút, `error_ratio` 0.25, `budget_consumed` 0.0466, page sau 34 phút.
- Postmortem (blameless):
  - **Tóm tắt.** Trong 60 phút từ phút 7800 của cửa sổ 30 ngày (ngày 6, 10:00 theo đồng hồ mô phỏng), 25% request tới dịch vụ trả lỗi. Sự cố tiêu 4.66% error budget 30 ngày (≈ 0.0466 × 432 ≈ 20 phút budget). On-call được page sau 34 phút.
  - **Ảnh hưởng.** Cứ 4 câu hỏi của khách thì 1 câu không được trả lời, kéo dài 1 giờ. SLO tháng chưa bị vi phạm.
  - **Timeline.** T+0: tỉ lệ lỗi tăng lên 0.25. T+34 phút: `page-fast` bắn (burn 60 phút vượt 14.4). T+36 phút: ticket bắn. T+60 phút: lỗi về mức nền.
  - **Nguyên nhân (giả thuyết).** Replay chỉ có tỉ lệ lỗi, không có mã lỗi. Lỗi ổn định 25% giống lỗi một phần ở provider (như `errors`, ~23% 503) hơn là sập toàn bộ (`outage` ~100%). Cần xác minh bằng log gateway.
  - **Phát hiện.** Cảnh báo đúng thiết kế, nhưng 34 phút là chậm với 25% lỗi: hơn nửa sự cố trôi qua trước khi có người biết.
  - **Điều gì làm tốt.** Không có page nhầm trước đó (noise pages = 0), nên on-call tin cảnh báo và phản ứng ngay.
  - **Hành động.**
    1. Thêm luật page cho burn rất cao ở cửa sổ ngắn hơn (ví dụ dài 15 / ngắn 2 phút, burn ~20) để rút thời gian phát hiện cho sự cố lỗi lớn, rồi replay lại để kiểm tra `blip` vẫn không bắn. *Owner: SRE.*
    2. Nếu xác nhận lỗi là 503 tạm thời từ provider: đảm bảo retry + breaker + fallback (Phần B) đang bật ở production. Lab cho thấy chúng đưa success ở `errors` từ 0.7681 lên 1.0. *Owner: gateway.*
    3. Thêm dashboard tách lỗi theo mã/model/tenant để rút bước khoanh vùng trong runbook E2. *Owner: SRE.*

## Ghi chú dùng AI

Claude Code được dùng để gom số liệu từ `results/*.json`, `results/ramp.csv` vào các bảng trên, điền thông tin máy đo, và làm các phép tính số học ở A2, A3, D2, E1, và chạy hai lượt ablation `results/b_retry`, `results/b_breaker` cho bảng B1 (kiểm lại: chạy lại `pct()` trên `results/baseline.requests.jsonl`, bấm lại máy tính). Phần lập luận (A1, B2, B3, C1–C3, D1–D3, E1–E3) cũng do Claude Code soạn nháp từ số liệu trong `results/` và mã `submission/policy.py`, `vlab/provider.py`, `lab.py`; tôi đã đọc lại và kiểm tra các phép tính trong đó (amp ≈ 1 + p + p², thời điểm page 25·t/60 > 14.4 và 8·t/360 > 6, W = 0.12 + 31 × 0.008).