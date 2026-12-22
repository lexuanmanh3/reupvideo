# VideoAgent Studio

Ứng dụng dựng video chạy trên trình duyệt (http://localhost:7860) cho Mac Apple Silicon: quét cảnh, tìm hook bằng lời thoại + hình ảnh, phân tích AI, dựng timeline, xuất MP4 ngang hoặc Shorts.

## Chạy

| Cách | Lệnh | Ghi chú |
|---|---|---|
| Trực tiếp trên Mac (khuyên dùng) | `bash 05-chay-tren-mac.sh` | Cần Homebrew. Lần đầu tự cài ffmpeg, whisper-cpp, python@3.12, thư viện Python và tải model (~600 MB). Có VideoToolbox, Whisper chạy GPU Metal, bám mặt người. |
| Docker | `bash 04-mo-studio.sh` | Cần image `videoagent-mac:07e9286` và workspace từ bộ VideoAgent-Mac-M1. Xuất bằng CPU, phiên âm qua API. |

Video đặt trong `~/Downloads/VideoAgent-Mac-M1/workspace` (nếu không có, bản Mac dùng `./workspace`). Chi tiết trong `HUONG-DAN.txt`, kết quả kiểm thử trong `KIEM-THU.txt`.

## Tính năng

- Quét chuyển cảnh bằng FFmpeg.
- Lời thoại và phụ đề miễn phí bằng Whisper.cpp; hiện lời thoại trên video và trong danh sách có mốc thời gian.
- Tìm hook trên máy: câu hỏi, từ khóa gây tò mò, tốc độ nói, âm lượng, chuyển cảnh.
- Phân tích AI qua OpenRouter hoặc Vilao (API kiểu OpenAI): gửi video hoặc khung hình kèm lời thoại.
- Xuất MP4 720p, VideoToolbox trên Mac, tự bám mặt người (MediaPipe/OpenCV), đốt phụ đề.
- Tạo hàng loạt Shorts từ video dài.
- Prompt video AI 6 phần (theo [muse-video-prompt-skill](https://github.com/masonmosen/muse-video-prompt-skill), MIT), tạo video qua `/v1/videos` (thử nghiệm), nối video, xem khung hình kiểm tra.
- Ghép phim dài: chọn hàng trăm clip từ nguồn bất kỳ (Google Flow, MoonReel…), xếp thứ tự, ghép thành một phim tối đa 4 giờ; ghép tiếp các tập thành phim lớn.
- Tạo video bằng tài khoản muse.ai của bạn qua [muse2api](https://github.com/czg86389-hub/muse2api) (MIT, không chính thức): đăng nhập trong Chrome riêng, xem lượt còn lại, làm tiếp khi hết lượt giữa chừng.

## Cấu trúc

```
studio/
  server.py    HTTP server chỉ nghe localhost, API cho giao diện
  engine.py    FFmpeg: quét cảnh, xuất video, gọi AI, phụ đề
  speech.py    Whisper.cpp và phiên âm qua API
  hooks.py     Đo âm lượng, chấm điểm hook trên máy
  reframe.py   Bám mặt người khi cắt khung dọc/vuông
  prompts.py   Prompt video AI 6 phần, tạo video qua API, nối video
  films.py     Ghép nhiều clip thành phim dài
  muse.py      Tạo video qua muse.ai: khởi động muse2api, đăng nhập, gửi từng đoạn
  muse_cookies.py  Đọc cookie muse.ai từ cửa sổ Chrome đăng nhập
  index.html, app.js, film.js, style.css   Giao diện (film.js: màn hình Ghép phim dài)
```

Không có API key nào trong mã. Key nhập trên giao diện, chỉ gửi tới nhà cung cấp đã chọn.
