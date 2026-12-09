# HUFS Curator

한국외대 서울캠퍼스 과목 인덱스를 사용해 진로별 수강 로드맵을 만드는 Windows 로컬 앱입니다. 학교의 공식 서비스와 독립적으로 개발합니다.

## 실행

1. Python 3.11 이상, Edge 또는 Chrome과 로그인된 Codex CLI를 준비합니다.
2. 본인이 사용할 권한이 있는 기존 로컬 과목 인덱스에서 `courses_clean.json`, `bm25_tokens.pkl`, `embeddings.npy`를 가져와 이 폴더의 `data/index/`에 둡니다. 신뢰할 수 있는 원본 인덱스만 사용하세요.
3. Windows ZIP을 받은 경우 `HUFS_Curator.exe`를 더블클릭합니다. 저장소 소스로 실행할 경우 `HUFS_Curator.cmd`를 사용할 수 있습니다. 최초 실행 시 Python 의존성을 설치합니다.
4. 처음 실행하면 **내 정보 입력**에서 본전공과 학년을 선택합니다. 이중(부)전공은 선택 항목이며, 이후 사이드바의 **내 정보**에서 수정할 수 있습니다.
5. Ask에서 진로를 입력하면 공개 채용공고의 담당업무를 바탕으로 하드·소프트 역량을 찾습니다. 강의계획서를 확인해 관련 과목을 입문·심화·실전 순으로 추천하고, 채용공고와 난이도 배치 근거를 표시합니다.

최종 추천은 스킬별 과목 검색과 강의계획서 발췌 조회를 한 번에 처리합니다. 완료된 Mine에서는 전체 시간과 측정 가능한 웹 검색·로컬 조회 시간을 확인할 수 있습니다. 그 외 시간에는 모델 응답, 통신, 앱 시작 등이 포함됩니다.

과목 검색은 기본적으로 다국어 E5-small 임베딩과 BM25를 함께 사용합니다. 첫 검색에서 캐시가 없으면 Hugging Face에서 약 470 MB의 ONNX 모델을 내려받습니다. 모델을 로드할 수 없으면 BM25로 검색합니다. 키워드 검색만 사용하려면 실행 환경에서 `HUFS_SEARCH_MODE=bm25`를 설정하세요.

앱은 루프백 주소에 바인딩됩니다. 사용 기록은 `exports/mines.json`에 보관됩니다. 진로 추천을 요청하면 입력과 필요한 과목 정보가 응답 생성을 위해 OpenAI에 전달됩니다.

강의계획서, 생성된 인덱스, 사용자 기록은 저장소에 포함하지 않습니다. 앱 소스는 MIT 라이선스를 사용합니다. 번들된 프런트엔드 라이브러리의 라이선스는 `assets/`에 포함되어 있습니다.


## ChatGPT 플랜 연결

앱 상단의 **Continue with ChatGPT**를 누른 뒤 시스템 브라우저에서 HUFS Curator 등록과 ChatGPT 플랜 사용을 승인합니다. 연결 후 추천을 한 번 실행하고 ChatGPT **설정 → 사용량 → 연결된 앱 한도**에서 HUFS Curator를 확인합니다. 연결 전에는 기존 Codex CLI 로그인을 사용합니다. 플랜 모델은 기본값이 계정에 없을 때 `HUFS_CHATGPT_PLAN_MODEL`로 지정할 수 있습니다.

토큰은 현재 Windows 사용자 계정의 DPAPI로 보호하여 `exports/chatgpt.dpapi`에 저장합니다. ChatGPT의 연결된 앱 설정에서 동의를 철회할 수 있습니다. 자세한 내용은 [OpenAI의 등록 문서](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)를 참고하세요.


## EXE 실행 파일 빌드 및 업데이트

Windows PowerShell에서 `powershell -ExecutionPolicy Bypass -File .\launcher\build.ps1`을 실행하면 폴더 루트에 `HUFS_Curator.exe`가 생성됩니다. EXE와 같은 폴더에 Python 앱, 초기 설치용 CMD 및 로컬 인덱스를 둡니다.

앱은 실행할 때 압축 파일에 들어 있는 소스를 사용합니다. GitHub의 변경 사항을 자동으로 내려받지 않습니다. 업데이트한 패키지를 같은 폴더에 풀면 기존 `exports/`의 기록과 ChatGPT 연결을 이어 사용할 수 있습니다. 새 패키지는 첫 실행에서 ONNX 검색에 필요한 의존성을 자동으로 설치합니다.
