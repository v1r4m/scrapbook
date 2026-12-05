# scrapbook
outfit inspo — 폴더 없이 사진을 한 곳에 쌓아두는 아카이브 (Flask).

## 로컬 실행
```bash
pip install -r requirements.txt
python app.py   # http://localhost:5000
```

## Coolify 배포
1. New Resource → 이 GitHub 레포 선택 → Build Pack: **Dockerfile**
2. Ports Exposes: `8000`
3. **Persistent Storage**: Destination Path `/data` (DB + 이미지가 여기 저장됨 — 꼭 설정!)
4. Environment Variables
   | 변수 | 설명 |
   |---|---|
   | `ADMIN_PASSWORD` | 설정하면 로그인해야 업로드/수정 가능. 비우면 누구나 편집 가능 |
   | `SECRET_KEY` | 세션 키 (없으면 `/data/.secret_key`에 자동 생성) |
   | `MAX_UPLOAD_MB` | 한 번에 올릴 수 있는 최대 용량, 기본 200 |
5. Health check: `/healthz`

## 데이터
- `/data/scrapbook.db` — SQLite
- `/data/uploads/` — 원본 이미지 (EXIF 회전 보정, HEIC → JPG 변환)
- `/data/thumbs/` — 그리드용 썸네일
