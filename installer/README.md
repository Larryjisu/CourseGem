# Windows x64 설치판 빌드

저장소 루트에서 실행합니다. 빌드 PC에는 Python 3.13 x64와 .NET Framework 4.8의 64비트 C# 컴파일러가 필요합니다. 테스트를 포함하면 약 3GB의 여유 공간을 권장합니다.

## 공개 베타의 의존성 재사용

1. [v0.1.0-beta.1 설치 파일](https://github.com/Larryjisu/CourseGem/releases/download/v0.1.0-beta.1/CourseGem_Setup.exe)을 다운로드 폴더에 저장합니다. 실행할 필요는 없습니다.
2. PowerShell에서 아래 명령을 실행합니다.

```powershell
py -3.13 installer/build.py --base "$HOME\Downloads\CourseGem_Setup.exe" --test
```

빌드 도구가 원본의 SHA-256을 검사한 뒤 Python 환경, Codex, 모델, 과목 인덱스와 라이선스만 가져옵니다. 앱 소스, 화면 리소스, 런처와 설치 프로그램은 현재 체크아웃에서 다시 빌드합니다. 결과는 `dist/CourseGem_Setup.exe`입니다. 이전 베타와 바이너리 해시가 다를 수 있습니다.

`--test`는 바탕화면에 바로가기를 만들지 않고 임시 폴더에 설치합니다. 내장 Codex 버전, 앱 모듈 로딩, 하이브리드 검색 모드와 384차원 임베딩 생성을 검사합니다. ChatGPT 로그인과 실시간 추천은 별도로 확인하세요.

## 직접 준비한 의존성으로 빌드

```powershell
py -3.13 installer/build.py --bundle D:\CourseGemBundle --test
```

아래 다섯 폴더만 전용 번들 디렉터리에 준비하세요. 각 폴더의 파일이 그대로 배포되므로 개인 설정, 토큰, 캐시, 사용자 기록을 넣지 마세요. 신뢰할 수 있고 재배포 권한이 있는 자료만 사용하세요. 특히 테스트는 번들 실행 파일과 Python pickle 데이터를 로드합니다.

| 폴더 | 준비물 |
| --- | --- |
| runtime | 독립 실행 가능한 Python 3.13 x64 배포본과 VC++ 런타임. python.exe, pythonw.exe, python313.dll, 표준 라이브러리와 requirements.txt의 패키지 포함 |
| codex | Windows x64 Codex CLI 배포 트리. bin/codex.exe, codex-path 및 codex-resources 포함 |
| model | intfloat/multilingual-e5-small의 tokenizer.json 및 onnx/model.onnx |
| data/index | 동일한 과목 순서로 생성한 courses_clean.json, bm25_tokens.pkl, embeddings.npy |
| notices | 구성 요소별 저작권 표시와 라이선스 |

기본 Python 설치본에서 runtime을 구성할 경우 전용 폴더에 실행 파일, DLL, DLLs와 Lib를 복사하고 깨끗한 가상환경의 Lib/site-packages를 사용하세요. runtime/python313._pth에 아래 경로를 지정합니다.

```text
..
.
DLLs
Lib
Lib/site-packages
import site
```

설치판은 앱을 사용자별 Programs/CourseGem 아래 새 폴더에 설치하고 바탕화면과 시작 메뉴에 바로가기를 만듭니다. 기록은 버전 폴더와 같은 위치의 exports에 보관합니다. 재설치 시 이전 버전 폴더는 자동 삭제되지 않습니다. 빌드 명령은 서명하거나 GitHub에 게시하지 않습니다.
