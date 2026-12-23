"""Excel export of observed board inventory; no fabricated IP or online evidence."""
from datetime import datetime
from rack_layout import physical_slots, discover_groups, board_group


def inventory_rows(cells, selection, connected, moves):
    groups=discover_groups(cells.values(), selection) if selection=='전체' else [selection]
    out=[];seen=set()
    def add(group,loc,cell):
        if cell is None:
            out.append((group.split(' / ')[0],group.split(' / ')[1],loc,'','','','미등록','','',''))
            return
        seen.add(cell.key)
        live=connected and cell.online is True and cell.key in moves.live and moves.macs.get(cell.key)==cell.board_mac and cell.key not in moves.conflicted
        link='ONLINE (실시간)' if live else ('ONLINE (저장/미검증)' if connected and cell.online is True else ('OFFLINE' if connected and cell.online is False else 'UNKNOWN'))
        ip=cell.wifi_ip
        evidence=('실시간 보고' if live and cell.wifi_ip_live else '마지막 보고 / 현재 미확인') if ip else '미보고'
        out.append((cell.erack_id,cell.group[1],loc,cell.board_mac,cell.fw_version,ip,link,evidence,cell.wifi_ip_at,cell.client_id_reported))
    for group in groups:
        for loc,cell in physical_slots(group,cells):add(group,loc,cell)
    if selection=='전체':
        for cell in sorted(cells.values(),key=lambda c:c.key):
            if cell.key not in seen:add(board_group(cell) or '',cell.location,cell)
    return out


def export_inventory(path, rows, endpoint):
    # Optional runtime dependency (Windows launcher/requirements installs it).
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    wb=Workbook();ws=wb.active;ws.title='보드 목록'
    ws.append(['E-Rack 보드 등록 및 관측 정보'])
    ws.merge_cells('A1:J1');ws['A1'].font=Font(size=16,bold=True,color='FFFFFF');ws['A1'].fill=PatternFill('solid',fgColor='17365D');ws.row_dimensions[1].height=28
    ws.append(['수집 시각',datetime.now().astimezone().isoformat(timespec='seconds'),'Broker',str(endpoint or '미연결')]);ws.append(['미등록은 Controller 관측 기준이며 빈 주소 보장이 아님. IP는 보드 보고값만 사용.'])
    ws.merge_cells('A3:J3')
    ws.append(['ERack ID','랙','Location Code','MAC 주소','FW Version','Wi-Fi IPv4','연결 상태','IP 확인 근거','IP 수신 시각','Client ID'])
    for row in rows:ws.append(row)
    for row in ws.iter_rows(min_row=5):
        for c in row:
            if isinstance(c.value,str):c.data_type='s' # never execute untrusted spreadsheet formulas
            if c.row%2==0:c.fill=PatternFill('solid',fgColor='F0F5FA')
    for c in ws[4]:c.font=Font(bold=True,color='FFFFFF');c.fill=PatternFill('solid',fgColor='25476B');c.alignment=Alignment(wrap_text=True)
    ws.row_dimensions[4].height=25
    for i,width in enumerate((15,14,23,23,15,20,25,32,35,39),1):ws.column_dimensions[get_column_letter(i)].width=width
    ws.freeze_panes='D5';ws.auto_filter.ref=f'A4:J{max(4,ws.max_row)}';ws.sheet_view.showGridLines=False
    wb.save(path)
