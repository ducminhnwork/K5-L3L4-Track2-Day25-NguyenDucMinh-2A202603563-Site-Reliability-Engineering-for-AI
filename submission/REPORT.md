# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Nguyễn Đức Minh · MSSV: 2A202603563 · Máy đo: Windows, Python 3.12.10

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** SLI chọn: TTFT (time-to-first-token) và TPOT (time-per-output-token), tách riêng vì chúng phản ánh hai trải nghiệm khác nhau. TTFT là độ trễ cảm nhận ngay khi bắt đầu dùng (quan trọng cho tương tác thời gian thực), còn TPOT là tốc độ "chảy chữ" khi đã bắt đầu sinh. Gộp hai số lại sẽ che mất vấn đề nếu chỉ một trong hai bị hỏng (ví dụ hàng đợi làm TTFT tệ nhưng model vẫn sinh token nhanh một khi đã bắt đầu).

**A2.** `results/baseline.json`: p95 TTFT = **219.0 ms** (137/137 request thành công, `meets_slo=true`). Tự tính lại bằng cách đọc `results/baseline.requests.jsonl`, lấy toàn bộ `ttft_ms` của request `status=200`, sắp xếp tăng dần rồi lấy phần tử tại chỉ số `min(n-1, int(0.95*n))` (đúng công thức `pct()` của `lab.py`, không nội suy):

```bash
python3 -c "
import json
ttft = sorted(json.loads(l)['ttft_ms'] for l in open('results/baseline.requests.jsonl') if json.loads(l).get('status')==200)
n = len(ttft)
print('n =', n, '| p95 tu tay =', ttft[min(n-1, int(0.95*n))])
"
```
Kết quả khớp với `results/baseline.json`.

**A3.** SLO availability = 99%/30 ngày → ngân sách lỗi = (1 − 0.99) × 30 × 24 × 60 = **432 phút/tháng**. Ở tải 300 request/phút, ngân sách đó tương đương **432 × 300 = 129.600 request lỗi** được phép trong 30 ngày.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau (starter vs. policy cuối, từ `results/chaos.json`):

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0.7681 / 172 ms / x1.0 | 0.0 / — (không có request nào thành công, p95 null) / x1.0 | 0.8395 / 203 ms / x1.0 |
| policy cuối (`results/chaos.json`) | 1.0 / 188 ms / x1.29 | 1.0 / 125 ms / x1.203 | 0.8642 / 1141 ms / x1.222 |

Starter không có retry/breaker/fallback (`amplification=1.0` mọi nơi): ở `outage`, `main-large` down hẳn và không có fallback nên **100% request mất trắng** (success=0.0). Thêm retry + circuit breaker + fallback-small đưa cả `errors` và `outage` lên thành công 1.0.

**B2.** Status được retry: `429, 502, 503, 504` — đều là lỗi tạm thời phía server/hạn mức, có cơ hội thành công nếu thử lại sau một khoảng chờ. Không retry `4xx` còn lại (vd. lỗi request sai định dạng) vì thử lại không đổi được kết quả, chỉ tốn thêm lượt gọi provider (tăng amplification vô ích).

**B3.** Đánh đổi `retry-after` ở `ratelimit`: success 0.8642, good 0.8025 nhưng p95 TTFT **1141 ms — vỡ SLO 800 ms**. Tôn trọng `retry-after` giúp không bị 429 dồn dập thêm (tránh thua thiệt về thành công), nhưng người dùng phải chờ đúng khoảng server yêu cầu, cộng dồn vào TTFT. Đây là đánh đổi thật: ưu tiên "cuối cùng vẫn thành công" thì TTFT xấu đi; muốn giữ TTFT thì phải chấp nhận bỏ cuộc sớm hơn (giảm success).

## Phần C: Công bằng giữa tenant và load shedding

**C1.** `tenant_rate_per_s=12.0`, `tenant_burst=18`. Chọn 12 vì nó phải **cao hơn** nhu cầu hợp lệ cao nhất từng đo được của một tenant đơn (8 req/s ở baseline/chaos, ~9.3 req/s mỗi tenant ở bậc 28 req/s của Phần D khi chia 3 tenant) — nếu đặt thấp hơn mức này (ví dụ 6), chính tenant hợp lệ cũng bị bucket của mình chặn oan (đã gặp lỗi này khi thử 6.0, baseline tụt xuống success=0.70). Đồng thời 12 vẫn thấp hơn nhiều so với yêu cầu thật của `noisy` (30 req/s) nên vẫn cắt được phần lớn traffic của nó. Burst=18 (~1.5s dự phòng ở rate 12) đủ hấp thụ biến động ngẫu nhiên của tiến trình Poisson mà không mở quá rộng.

**C2.** So sánh trước/sau (`results/before/fairness.json` vs `results/fairness.json`):

| | shop good_rate (p95 TTFT) | noisy good_rate (p95 TTFT) |
|---|---|---|
| starter (không giới hạn tenant, không shed) | 0.1111 (9969 ms) | 0.0525 (9938 ms) |
| policy cuối (bucket + shedding) | 0.9444 (750 ms) | 0.4164 (766 ms) |

Starter không tách tenant: `noisy` chiếm hết hàng đợi khiến TTFT của cả `shop` lẫn `noisy` dồn lên tới ~10 giây (gần timeout), shop — khách hàng trả tiền đàng hoàng — chỉ còn 11% request đạt SLO. Sau khi thêm token bucket theo tenant và shedding sớm, `shop` được cách ly khỏi noisy và đạt 94.44%. Lý do chặn sớm (503 từ `should_shed`) tốt hơn xếp hàng: hàng đợi càng dài thì TTFT của **mọi** request đang chờ càng tăng — kể cả request hợp lệ của shop — trong khi 503 trả về ngay giúp client biết để thử lại sau, và giữ TTFT của các request được nhận vào ở mức chấp nhận được.

**C3.** Với nhiều replica gateway, `TokenBucket` trong bộ nhớ của từng tiến trình sẽ không còn đúng (mỗi replica tự đếm riêng → tổng thực tế vượt rate đã cấu hình theo đúng số replica). Bản production cần một bucket **dùng chung** qua Redis, cập nhật nguyên tử bằng Lua script (`EVAL`) để tránh race condition giữa các replica gọi đồng thời. Quan trọng: giới hạn phải tính theo **token tiêu thụ thực tế** (số token sinh ra) chứ không phải theo số request, vì chi phí xử lý mỗi request (và chi phí thật với provider) phụ thuộc độ dài output, không phải số lượng request.

## Phần D: Capacity, đầu gối, Little's law

**D1.** `results/ramp_meta.json`: `max_goodput_rps = 16.67`, đạt ở quanh bậc 16–20 req/s — đó là "đầu gối" (knee) của hệ thống. Ở tải vượt xa capacity (28 req/s), goodput vẫn giữ được **15.83** (≈95% đỉnh) nhờ `max_inflight=16` chặn bớt trước khi hàng đợi phình ra làm hỏng TTFT của tất cả, thay vì để goodput sụp đổ như khi dùng `max_inflight=24` (lúc đó goodput ở 28 req/s chỉ còn ~19% đỉnh, đo được trong quá trình thử nghiệm).

**D2.** Little's Law: L = λW. Capacity lý thuyết ước theo số slot thật của provider (6) và thời gian chiếm slot trung bình (~0.4s, suy từ chú thích "capacity ~15 req/s" của `lab.py`): 6 / 0.4 = **15 req/s**, rất khớp với `max_goodput_rps=16.67` đo thực tế. Ở gần đầu gối (20 req/s offered), good throughput = 20 × 0.8621 ≈ 17.2 req/s — xấp xỉ giới hạn trên, cho thấy hệ thống đang vận hành sát capacity thật chứ không phải do đo sai.

**D3.** Để chịu 60 req/s với mỗi instance giữ goodput bền vững ~15–16.67 req/s: cần tối thiểu **⌈60 / 16.67⌉ = 4 replica**. Giả định: tải được cân bằng đều giữa các replica (round-robin/least-conn), và theo C3, rate limit/breaker phải dùng trạng thái dùng chung (Redis) — nếu không, mỗi replica tự giới hạn riêng sẽ khiến tổng mức chấp nhận thực tế lớn hơn dự kiến khi số replica tăng.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** 3 luật burn-rate đa cửa sổ (`submission/alerts.json`):
- `fast-burn-1h`: burn_rate 14.4 trong 1h → tiêu 14.4 × (1/720) ≈ **2% ngân sách/giờ** → page.
- `slow-burn-6h`: burn_rate 6.0 trong 6h → tiêu 6 × (6/720) ≈ **5% ngân sách/6 giờ** → page.
- `chronic-3d`: burn_rate 1.0 trong 3 ngày (72h) → tiêu 1 × (72/720) = **10% ngân sách/3 ngày** → chỉ ticket, không đánh thức ai vì tốc độ rò rỉ chậm, còn nhiều thời gian xử lý.

Yêu cầu cả cửa sổ ngắn lẫn dài cùng vượt ngưỡng giúp lọc các đợt tăng ngắn (`blip`, 3 phút) và nhiễu ngẫu nhiên (`noise_pages=0`), vì chúng không đủ dài để làm cửa sổ dài vượt ngưỡng.

**E2.** Runbook khi `fast-burn-1h` page:
1. Xem `results`/log gateway để biết tenant/scenario nào đang lỗi nhiều, mã lỗi chủ yếu là gì (503/429/timeout).
2. Kiểm tra trạng thái circuit breaker — đã mở (open) chưa, có đang fallback sang `fallback-small` không.
3. Nếu lỗi do provider chính (`main-large`) down: xác nhận `fallback_share` tăng, kiểm tra `fallback-small` có đủ sức chịu tải không.
4. Nếu lỗi do bị rate-limit (429 tăng vọt): kiểm tra có traffic bất thường từ một tenant không, cân nhắc tạm siết `tenant_rate_per_s`/`should_shed` cho tenant đó.
5. Cập nhật kênh incident, theo dõi tiếp burn rate cửa sổ ngắn cho tới khi xuống dưới ngưỡng rồi mới đóng alert.

**E3.** Postmortem `fast_burn` (không quy trách nhiệm cá nhân):
- **Tóm tắt**: Từ phút 7800, lỗi xảy ra ở mức 25% trong 60 phút liên tục, tiêu khoảng 4.66% ngân sách lỗi 30 ngày chỉ trong 1 giờ. Alert page bắn sau 34 phút kể từ lúc bắt đầu (độ trễ do cần cả cửa sổ ngắn 5 phút lẫn cửa sổ dài 60 phút cùng xác nhận, để tránh page vì một đợt tăng ngắn hạn).
- **Tác động**: trong 60 phút, khoảng 1/4 lượng request bị ảnh hưởng (lỗi hoặc không đạt SLO TTFT).
- **Nguyên nhân**: mô phỏng chaos tăng tỉ lệ lỗi phía provider (kịch bản tổng hợp của lab, không phải sự cố thật).
- **Khắc phục/đề xuất**: (a) rà lại ngưỡng mở breaker để cô lập lỗi nhanh hơn trong các sự cố tương tự; (b) đảm bảo `fallback-small` đủ công suất dự phòng khi `main-large` gặp sự cố kéo dài; (c) cân nhắc rút ngắn cửa sổ ngắn một chút để giảm độ trễ phát hiện (34 phút) mà vẫn giữ khả năng lọc nhiễu.
- **Bài học**: cơ chế alert đa cửa sổ đánh đổi tốc độ phát hiện lấy khả năng chống nhiễu — độ trễ 34 phút là chấp nhận được cho mức "page", không cần phản ứng theo giây.

## Ghi chú dùng AI

Dùng Claude để viết `policy.py`/`alerts.json` và đọc số liệu trong `results/` để chẩn đoán lỗi (vd. bucket per-tenant chặn nhầm traffic hợp lệ). Đã tự chạy lại toàn bộ `python lab.py all` trên máy thật để kiểm chứng số liệu trước khi đưa vào báo cáo.
