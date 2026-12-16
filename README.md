<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/banner-dark.svg">
    <img src="assets/banner-light.svg" width="520" alt="CourseGem">
  </picture>
</p>

<p align="center"><strong>다른 전공에 숨어 있는, 내 진로의 보석 같은 수업을 찾아요.</strong></p>

<p align="center">
  <a href="https://github.com/Larryjisu/CourseGem/releases/download/v0.1.0-beta.3/CourseGem_Setup.exe"><img src="assets/download-windows.svg" width="280" alt="Windows 설치 파일 다운로드"></a>
</p>

<p align="center">
  <a href="#시작하기">시작하기</a> ·
  <a href="#추천-방식">추천 방식</a> ·
  <a href="https://github.com/Larryjisu/CourseGem/releases">릴리스</a> ·
  <a href="https://github.com/Larryjisu/CourseGem/issues">문제 신고</a>
</p>

CourseGem은 희망 직무의 채용공고를 분석해 한국외대 서울캠퍼스에서 들을 수 있는 타전공·교양 수업을 추천합니다. 2026학년도 2학기 1,219개 과목을 대상으로 하며, 학교와 독립적으로 개발한 비공식 앱입니다.

## 시작하기

1. Windows x64에서 [CourseGem_Setup.exe](https://github.com/Larryjisu/CourseGem/releases/download/v0.1.0-beta.3/CourseGem_Setup.exe)를 다운로드해 실행하세요. 베타 버전이며 파일 크기는 약 635MB입니다.
2. 설치가 끝나면 앱이 자동으로 열립니다. 왼쪽 상단에서 **beta.3**를 확인하세요. 다음부터는 바탕화면의 **CourseGem**을 실행하세요.
3. **Continue with ChatGPT**로 로그인하고 **내 정보**에서 전공과 학년을 설정하세요.
4. **Ask**에 희망 직무를 입력하세요. 예를 들어 “은행에서 자금세탁방지 업무를 하고 싶어요”라고 적으면 관련 과목과 추천 근거를 볼 수 있습니다.

설치판에는 Python, Codex CLI, 검색 모델과 과목 데이터가 포함돼 있습니다. 공고 수집과 AI 추천에는 인터넷 연결이 필요합니다.

> **Code → Download ZIP**은 개발자용 소스 코드입니다. 설치하려면 위의 **Windows 다운로드** 버튼을 사용하세요.

## 추천 방식

1. 희망 진로를 입력하고 본전공·이중전공 또는 부전공과 학년을 설정합니다.
2. 링커리어, 인디스워크, 원티드, 직행, 점핏에서 공고를 수집합니다. 기본 3개를 목표로 최대 5개 공고의 열람을 시도하고, 읽은 담당업무를 저장합니다. 공고가 없으면 재시도할 수 있습니다.
3. 업무에서 필요한 지식과 업무 문제를 도출하고 학문적 개념·학습 목표·검색어로 연결합니다.
4. BM25와 다국어 E5-small로 타전공과 교양 후보를 찾고 강의계획서 근거를 검토합니다.
5. 선택 전공의 과목명 목록과 비교해 같거나 유사한 이름의 과목을 제외합니다. 띄어쓰기·숫자·괄호 차이는 앱이 검사하고, 번역명 등 이름 유사성은 에이전트가 판단합니다.
6. 새로운 학습 내용과 추천 근거를 남기고 입문·심화·실전 순으로 보여줍니다. 상세 근거, 수강 조건, 대체 과목과 출처는 펼쳐볼 수 있습니다.

## 데이터와 추천 범위

- 현재 데이터는 2026학년도 2학기 서울캠퍼스 1,219과목입니다. 1학기 과목은 포함하지 않아 해당 과목과의 중복은 비교하지 못합니다.
- 본전공·이중전공의 전공과목은 검색과 최종 저장 단계에서 제외합니다. 교양은 추천 대상에 포함합니다.
- 개요·주차 내용이 모두 비어 있거나 미정인 과목은 정보 부족 outlier로 검색에서 제외합니다. 개요가 있으면 그 범위에서 검토합니다.
- 과목명 유사성 판단에는 오류가 있을 수 있습니다. 수강신청 가능 여부는 개설학과·분반의 조건을 확인해야 합니다.

## ChatGPT 플랜 연결

진로 추천을 요청하면 입력 내용과 관련 과목 정보가 OpenAI에 전달됩니다.

앱 상단의 **Continue with ChatGPT**를 누른 뒤 시스템 브라우저에서 HUFS Curator 등록과 ChatGPT 플랜 사용을 승인합니다. 연결 후 추천을 한 번 실행하고 ChatGPT **설정 → 사용량 → 연결된 앱 한도**에서 HUFS Curator를 확인합니다. ChatGPT 연결 전에 질문을 보내면 연결 안내창이 열립니다. 승인 후에는 입력한 질문을 다시 전송하세요. 플랜 모델은 기본값이 계정에 없을 때 `HUFS_CHATGPT_PLAN_MODEL`로 지정할 수 있습니다.

토큰은 현재 Windows 사용자 계정의 DPAPI로 보호하여 `exports/chatgpt.dpapi`에 저장합니다. ChatGPT의 연결된 앱 설정에서 동의를 철회할 수 있습니다. 자세한 내용은 [OpenAI의 등록 문서](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)를 참고하세요.



## 개발자용 소스 실행

1. Python 3.11 이상, Edge 또는 Chrome과 Codex CLI를 준비합니다.
2. 본인이 사용할 권한이 있는 기존 로컬 과목 인덱스에서 `courses_clean.json`, `bm25_tokens.pkl`, `embeddings.npy`를 가져와 이 폴더의 `data/index/`에 둡니다. 신뢰할 수 있는 원본 인덱스만 사용하세요.
3. `HUFS_Curator.cmd`를 실행합니다. 처음 실행할 때 Python 패키지를 설치합니다.

과목 검색은 기본적으로 다국어 E5-small 임베딩과 BM25를 함께 사용합니다. 첫 검색에서 캐시가 없으면 Hugging Face에서 약 470 MB의 ONNX 모델을 내려받습니다. 모델을 로드할 수 없으면 BM25로 검색합니다. 키워드 검색만 사용하려면 실행 환경에서 `HUFS_SEARCH_MODE=bm25`를 설정하세요.

앱은 루프백 주소에 바인딩됩니다. 사용 기록은 `exports/mines.json`에 보관됩니다. 진로 추천을 요청하면 입력과 필요한 과목 정보가 응답 생성을 위해 OpenAI에 전달됩니다.

강의계획서, 생성된 인덱스, 사용자 기록은 소스 ZIP에 포함하지 않습니다. 앱 소스는 MIT 라이선스를 사용합니다. 번들된 프런트엔드 라이브러리의 라이선스는 `assets/`에 포함되어 있습니다.


## Windows 설치판 빌드

[설치판 빌드 가이드](installer/README.md) · [빌드 스크립트](installer/build.py) · [설치 프로그램 소스](installer/Setup.cs)

빌드용 [beta.1 설치 파일](https://github.com/Larryjisu/CourseGem/releases/tag/v0.1.0-beta.1)을 다운로드 폴더에 둔 뒤 저장소 루트에서 실행합니다. 현재 소스와 베타의 의존성을 묶어 `dist/CourseGem_Setup.exe`를 만들고 오프라인 검색 모델을 검사합니다.

```powershell
py -3.13 installer/build.py --base "$HOME\Downloads\CourseGem_Setup.exe" --test
```

## 개발용 런처 빌드

Windows PowerShell에서 `powershell -ExecutionPolicy Bypass -File .\launcher\build.ps1`을 실행하면 폴더 루트에 `HUFS_Curator.exe`가 생성됩니다. EXE와 같은 폴더에 Python 앱, 초기 설치용 CMD 및 로컬 인덱스를 둡니다.

이 명령은 소스 실행용 런처를 만듭니다. 전체 설치판은 [Releases](https://github.com/Larryjisu/CourseGem/releases)에서 받으세요.
