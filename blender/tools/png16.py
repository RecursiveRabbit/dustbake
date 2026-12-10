"""png16.py — decode 16-bit PNG correctly (PIL misreads 16-bit RGB)."""
import struct, zlib
import numpy as np
def decode16(path):
    b=open(path,'rb').read(); pos=8; idat=b''
    while pos < len(b):
        ln=struct.unpack('>I', b[pos:pos+4])[0]; typ=b[pos+4:pos+8]; data=b[pos+8:pos+8+ln]
        if typ==b'IHDR': w,h,bd,ct = struct.unpack('>IIBB', data[:10])
        elif typ==b'IDAT': idat+=data
        pos += 12+ln
    raw=zlib.decompress(idat); ch={0:1,2:3,6:4}[ct]; stride=w*ch*bd//8; bpp=ch*bd//8
    out=bytearray(); prev=bytearray(stride); i=0
    for y in range(h):
        f=raw[i]; i+=1; line=bytearray(raw[i:i+stride]); i+=stride
        if f==1:
            for x in range(bpp,stride): line[x]=(line[x]+line[x-bpp])&255
        elif f==2:
            for x in range(stride): line[x]=(line[x]+prev[x])&255
        elif f==3:
            for x in range(stride):
                a=line[x-bpp] if x>=bpp else 0
                line[x]=(line[x]+((a+prev[x])>>1))&255
        elif f==4:
            for x in range(stride):
                a=line[x-bpp] if x>=bpp else 0
                c=prev[x-bpp] if x>=bpp else 0
                bb=prev[x]; pp=a+bb-c
                pa,pb,pc=abs(pp-a),abs(pp-bb),abs(pp-c)
                pr=a if (pa<=pb and pa<=pc) else (bb if pb<=pc else c)
                line[x]=(line[x]+pr)&255
        out+=line; prev=line
    arr=np.frombuffer(bytes(out), dtype='>u2').reshape(h,w,ch)
    return arr[...,0].astype(np.float32)/65535.0
