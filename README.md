# 디스코드 주식봇

한국·미국 주식의 시세 조회, 가격 알림, 모의투자를 하는 봇입니다.

## 1. 디스코드에 봇 등록

1. https://discord.com/developers/applications 에서 **New Application**으로 앱을 만듭니다.
2. **Bot** 탭에서 **Reset Token**을 눌러 토큰을 복사합니다. 토큰은 봇의 비밀번호이니 아무에게도 보여주지 마세요.
3. **OAuth2 > URL Generator**에서 `bot`, `applications.commands`를 체크합니다.
4. 아래 권한 목록에서 `View Channels`, `Send Messages`, `Send Messages in Threads`, `Embed Links`, `Attach Files`를 체크합니다.
5. 만들어진 주소를 브라우저에서 열어 내 서버에 봇을 초대합니다.

Privileged Gateway Intents는 켜지 않아도 됩니다.

## 2. 실행 (Python 3.11 이상)

Windows:

    py -m venv venv
    venv\Scripts\activate
    pip install -r requirements.txt
    copy .env.example .env

macOS / Linux:

    python3 -m venv venv
    source venv/bin/activate
    pip install -r requirements.txt
    cp .env.example .env

`.env`를 열어 `DISCORD_TOKEN=` 뒤에 토큰을 붙여넣고 실행합니다.

    python bot.py

"명령어 8개 등록 완료"와 "로그인 완료"가 나오면 디스코드에서 `/시세`를 입력해 보세요.
명령어가 안 보이면 디스코드를 새로고침(Ctrl+R)합니다.

## 명령어

| 명령어 | 하는 일 |
|---|---|
| `/시세 종목 [기간]` | 현재가와 차트. 버튼으로 1일·1주·1개월·1년 전환 |
| `/매수 종목 수량` | 가상 머니로 매수. 수량에 `전부` 가능 |
| `/매도 종목 수량` | 보유 주식 매도. 수량에 `전부` 가능 |
| `/잔고` | 내 현금과 종목별 수익률 |
| `/포트폴리오 [참여자]` | 다른 참여자의 종목별 수익률과 비중 |
| `/랭킹` | 서버 수익률 순위 (30초에 한 번) |
| `/거래내역` | 최근 거래 10건 |
| `/알림 추가·목록·삭제` | 목표가 도달 시 채널이나 DM으로 한 번 알림 |

- 종목은 이름(`삼성전자`), 코드(`005930`), 미국 티커(`AAPL`)로 입력합니다.
- 별명도 됩니다: `삼전`, `하닉`, `현차`, `엔비`, `쏙쓸`, `솔탑투`, `슨피`(SPY ETF) 등. 새 별명은 `aliases.py`에 추가하세요.
- 사전에 없는 줄임말은 시가총액 상위 300개 종목에서 찾고, 후보가 하나일 때만 자동으로 고릅니다.
- 한국 회사명과 미국 티커가 겹치면 한국 종목이 우선입니다. 미국 쪽은 `$GS`처럼 앞에 `$`를 붙입니다.

## 모의투자 규칙

- 서버마다 1,000만 원으로 시작합니다. `.env`의 `START_CASH`로 바꿀 수 있습니다.
- 정규장 시간에만 거래되고, 미국 주식은 그때의 환율로 원화 계산합니다.
- 수수료, 세금, 배당은 없습니다.

## 알아둘 점

- 시세는 Yahoo Finance의 비공식 경로(yfinance)로 받습니다. 한국 주식은 보통 20분쯤 지연되고, 요청이 많으면 잠시 막힙니다. 실제 매매 판단에는 증권사 시세를 쓰세요.
- 시세가 지연되므로 실시간 시세를 보는 사람이 모의투자에서 유리할 수 있습니다.
- 주식 분할은 자동으로 반영되지 않습니다. 분할된 종목을 들고 있으면 손익이 틀어집니다.
- 봇은 프로그램이 켜져 있는 동안만 동작합니다. 24시간 쓰려면 항상 켜 둔 PC나 서버에서 실행하세요.
- 지갑과 알림은 `stockbot.db`에 저장됩니다. 이 파일을 지우면 모두 초기화됩니다.

## 파일

- `bot.py`: 명령어와 알림
- `market.py`: 종목 검색, 시세, 차트
- `aliases.py`: 종목 별명 사전
- `store.py`: 지갑, 거래, 알림 저장
- `test_bot.py`: 테스트 (`pip install pytest` 후 `python -m pytest`)
