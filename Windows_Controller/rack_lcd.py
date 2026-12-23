"""WCS LCD replica: landscape 960x240, firmware RGB565 palette and 5x7 font.
Only MQTT-observed DISPLAY is rendered; not a physical LCD acknowledgement.
Default firmware AutoFit, not device-specific local settings or touch menus.
"""
from functools import lru_cache

# FONT5X7 from bundled ESP32_ERack_240x960.ino (bit 0 = top).
FONT = bytes.fromhex(
    '0000000000'
    '00005f0000'
    '0007000700'
    '147f147f14'
    '242a7f2a12'
    '2313086462'
    '3649552250'
    '0005030000'
    '001c224100'
    '0041221c00'
    '14083e0814'
    '08083e0808'
    '0050300000'
    '0808080808'
    '0060600000'
    '2010080402'
    '3e5149453e'
    '00427f4000'
    '4261514946'
    '2141454b31'
    '1814127f10'
    '2745454539'
    '3c4a494930'
    '0171090503'
    '3649494936'
    '064949291e'
    '0036360000'
    '0056360000'
    '0008142241'
    '1414141414'
    '4122140800'
    '0201510906'
    '324979413e'
    '7e1111117e'
    '7f49494936'
    '3e41414122'
    '7f4141221c'
    '7f49494941'
    '7f09090101'
    '3e41415132'
    '7f0808087f'
    '00417f4100'
    '2040413f01'
    '7f08142241'
    '7f40404040'
    '7f0204027f'
    '7f0408107f'
    '3e4141413e'
    '7f09090906'
    '3e4151215e'
    '7f09192946'
    '4649494931'
    '01017f0101'
    '3f4040403f'
    '1f2040201f'
    '7f2018207f'
    '6314081463'
    '0304780403'
    '6151494543'
    '00007f4141'
    '0204081020'
    '41417f0000'
    '0402010204'
    '4040404040'
    '0001020400'
    '2054545478'
    '7f48444438'
    '3844444420'
    '384444487f'
    '3854545418'
    '087e090102'
    '081454543c'
    '7f08040478'
    '00447d4000'
    '2040443d00'
    '007f102844'
    '00417f4000'
    '7c04180478'
    '7c08040478'
    '3844444438'
    '7c14141408'
    '081414187c'
    '7c08040408'
    '4854545420'
    '043f444020'
    '3c4040207c'
    '1c2040201c'
    '3c4030403c'
    '4428102844'
    '0c5050503c'
    '4464544c44'
    '0008364100'
    '00007f0000'
    '0041360800'
    '0402040804')


def fit_size(length, height, maximum=48):
    # Firmware rackFitBoxFont, full box 936x224, 6x8 glyph cell.
    return max(1,min(maximum, (936-6)//max(1,6*length), (height-2)//8))


def rfid_layout(text):
    """Return (line, x, y, scale) in native LCD pixels, ink-centered."""
    if not text:return []
    lines=1;best=1
    for n in range(1,min(3,len(text))+1):
        size=fit_size((len(text)+n-1)//n,224//n)
        if size>best+(2 if n>1 else 0):best=size;lines=n
    out=[];start=0
    for i in range(lines):
        length=len(text)//lines+(i<len(text)%lines)
        part=text[start:start+length];start+=length
        top=8+224*i//lines;height=8+224*(i+1)//lines-top
        size=fit_size(length,height,best)
        # Visible ink bounds, not blank glyph side bearings.
        cols=[j*6+k for j,ch in enumerate(part) for k,b in enumerate(glyph(ch)) if b]
        left=min(cols)*size if cols else 0
        right=(max(cols)+1)*size-1 if cols else max(0,len(part)*6*size-1)
        x=12+(936-(right-left+1))//2-left
        y=top+max(0,(height-8*size)//2)
        out.append((part,x,y,size))
    return out


def glyph(ch):
    i=ord(ch) if 32<=ord(ch)<=126 else 63
    return FONT[(i-32)*5:(i-32)*5+5]


@lru_cache(maxsize=128)
def rfid_ppm(text,width,height):
    """Tk-compatible PPM, native-font black pixels on full green LCD.
    Scale glyph edges to the preview; no extra screen labels or ellipsis.
    """
    pixels=bytearray(b'\x00\xff\x00'*(width*height))
    for line,x,y,size in rfid_layout(text):
        for j,ch in enumerate(line):
            for k,bits in enumerate(glyph(ch)):
                sx=x+(j*6+k)*size
                x0=max(0,round(sx*width/960));x1=min(width,round((sx+size)*width/960))
                if x1<=x0:continue
                for row in range(7):
                    if not bits & (1<<row):continue
                    sy=y+row*size
                    y0=max(0,round(sy*height/240));y1=min(height,round((sy+size)*height/240))
                    for yy in range(y0,y1):
                        offset=(yy*width+x0)*3
                        pixels[offset:offset+(x1-x0)*3]=b'\x00'*((x1-x0)*3)
    return f'P6\n{width} {height}\n255\n'.encode('ascii')+pixels
