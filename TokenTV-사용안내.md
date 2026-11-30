# TokenTV 사용 안내

시계 주소는 시계에 표시된 IP를 사용합니다(예: `http://192.168.0.50`). 웹 대시보드는 <http://127.0.0.1:8787>입니다.

시계는 웹 Neon Cyberpunk 디자인을 240×240에 맞춘 두 카드로 표시합니다. Claude 카드에는 5시간(5H)과 주간(WK) 사용량·리셋 시간을 함께 표시하고, Codex 카드는 주간 사용량을 표시합니다. 두 한도는 같은 Claude 계정에서 가져오되 값과 리셋 시각은 각각 유지합니다. 로고 박스·검은 유리 패널·그라데이션 네온 테두리·연속 게이지를 사용합니다. 숫자와 게이지는 남은 한도의 비율(100% - 사용 비율)이며, 남은 양이 적을수록 경고색으로 표시합니다. 리셋 글꼴은 24픽셀입니다. 기존 설정의 화면 ID는 `quota-windows`를 유지합니다.

상태 아이콘은 Claude·Codex 각 카드의 오른쪽 위에 한 개씩 표시합니다. 빨간 물음표는 waiting, 하늘색 회전 로딩 링은 working이며 idle이면 숨깁니다. 미확인 상태는 회색 가로선입니다. 웹과 같은 Claude 스파크·Codex 큐브 로고를 사용하고 로딩 링은 23픽셀입니다.

Claude·Codex hook 이벤트를 세션별로 집계합니다. 하나라도 waiting이면 waiting, 그다음은 working, 모두 종료된 경우 idle입니다. 한 작업이 끝나도 다른 실행 중인 작업의 표시를 지우지 않습니다. 앱을 여는 SessionStart는 idle이고 입력 제출 UserPromptSubmit부터 working입니다. hook 이벤트 도착 시 기존 사용량으로 화면을 갱신합니다. 화면 전송은 사용량 조회와 별도 스레드에서 실행하므로 조회 완료를 기다리지 않습니다. 진행 중인 기기 업로드가 있으면 완료 직후 최신 상태를 다시 전송합니다.

로컬 상태 동기화·프로세스 생존 확인은 working 작업이 하나라도 있으면 10초마다, 없으면 60초마다 수행합니다. 사용량 조회는 상태 확인과 별도 스레드에서 작업 여부와 관계없이 60초마다 수행합니다. waiting이 우선 표시되더라도 다른 working 작업이 있으면 상태 확인은 10초 주기를 유지합니다. Claude 호출 제한 시에는 서버의 재시도 시각과 대기 간격을 우선합니다. 2초 폴링과 10분 대기 주기는 제거했습니다. 리셋 시각에는 추가 조회합니다. 같은 만료 리셋 시각을 계속 반환하면 해당 시각의 추가 조회는 한 번만 수행하고 정기 주기로 돌아갑니다. 강제 종료된 작업은 정기 확인 때 집계에서 제외합니다.

working 화면은 12프레임·프레임당 80ms의 반복 GIF입니다. 숫자와 배경은 고정됩니다. GIF는 기기에서 자체 재생하며, working이 없어지면 정적 JPEG로 전환합니다. PC나 TokenTV가 꺼져 있으면 마지막 전송 화면을 유지합니다. 값이 없으면 `--`, 이전 값이면 `OLD`로 표시합니다.

저장소 루트에서 `& .\.venv\Scripts\python.exe -m token_tv.install_hooks`로 사용자 홈의 `.claude/settings.json`과 `.codex/hooks.json`에 상태 hook을 등록할 수 있습니다. Codex에서는 `/hooks` 화면에서 새 정의를 검토하고 신뢰해야 합니다. 기존 hook 정의는 사용자 홈의 `.config/token-tv/hook-backups`에 백업됩니다.

이미 실행 중이던 세션은 새 hook을 확실히 읽도록 다시 시작하는 것이 좋습니다. 기존 세션의 상태는 1분 정기 동기화로도 반영됩니다. 클라우드에만 있는 대화와 다른 PC의 작업은 대상이 아닙니다. 질문과 대화 내용은 hook 전송·대시보드 출력에서 제외합니다. 현재 집계는 <http://127.0.0.1:8787/activity>에서 확인할 수 있습니다.

`TokenTV.cmd`를 실행하면 서버와 대시보드를 엽니다. 이미 실행 중이면 실행 중인 서버를 사용합니다.

서버를 종료하려면 `Stop-TokenTV.cmd`를 더블클릭하면 됩니다. PowerShell 명령은 저장소 루트에서 실행합니다.

```powershell
& .\Stop-TokenTV.ps1
```

원래 시계 화면으로 되돌리려면 먼저 TokenTV를 종료하고 다음 명령을 실행합니다.

```powershell
& .\.venv\Scripts\python.exe -X utf8 -m token_tv run --restore-display --state-dir "$env:USERPROFILE\.config\token-tv\state"
```

계정은 기존 Claude·Codex CLI 로그인을 사용합니다. Claude 인증 만료 시 공식 CLI의 도구 없는 짧은 요청으로 갱신을 시도하며 소량의 사용량을 소비할 수 있습니다. 새 로그인이 필요하면 공식 CLI에서 로그인한 뒤 TokenTV를 다시 실행합니다. 기기에 표시하기 전의 테마·사진 선택은 로컬에 백업합니다.

참고: [GeekMagic-AI-Status](https://github.com/MacheteFlow/GeekMagic-AI-Status), [Codex hooks](https://learn.chatgpt.com/docs/hooks), [Claude hooks](https://code.claude.com/docs/en/hooks).
