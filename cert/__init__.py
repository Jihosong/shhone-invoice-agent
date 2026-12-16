"""성적서(호닝 검사 보고서) 자동화 1단계: 현장 양식 스캔 → 읽기 → 제출용 PDF.

forms  양식 그리기(현장용·제출용 같은 코드) + 칸 위치 layouts/<종류>.json
align  래스터·코너마크·기울기 보정·QR      vision  칸 조각 → Claude 비전
products 제빙기 품목표·기본 공차(나까조·해길)
values 값 정규화·범위 검사                 reader  스캔 → 보고서(Report)
output 제출용 PDF·검토 JPG                 store   DB certs
watch  받은함 감시                         cli     agent.py cert …
"""


class CertError(Exception):
    """이 파일은 사람이 봐야 함 (inbox\\확인필요). str = '[정렬 실패] 1쪽 …'."""
