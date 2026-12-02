import struct, sys, collections
def read(path):
    d=open(path,"rb").read(); le = d[:4]==b"\xd4\xc3\xb2\xa1"; E="<" if le else ">"
    link=struct.unpack(E+"I",d[20:24])[0]; off=24
    while off+16<=len(d):
        ts,us,cl,ol=struct.unpack(E+"IIII",d[off:off+16]); off+=16; p=d[off:off+cl]; off+=cl
        ip = p[14:] if link==1 else p[4:]
        if len(ip)<28 or ip[9]!=17: continue
        ihl=(ip[0]&15)*4; src=".".join(map(str,ip[12:16])); u=ip[ihl:]
        yield ts+us/1e6, src, u[8:]
for path,radio in (("g7250-audio.pcap","192.168.55.15"),("ic705-audio.pcap","192.168.55.253")):
    pk=list(read(path)); t0=pk[0][0]
    c=collections.Counter(); per=collections.defaultdict(lambda: collections.Counter())
    for t,src,b in pk:
        who="radio" if src==radio else "us"
        typ=struct.unpack("<H",b[4:6])[0] if len(b)>=6 else -1
        kind="audio" if len(b)>0x18 and typ==0 else f"type{typ}/len{len(b)}"
        c[(who,kind)]+=1
        if t-t0<20: per[int(t-t0)][(who,"audio" if kind=="audio" else ("ping" if typ==7 else "idle" if typ==0 else f"t{typ}"))]+=1
    print("==",path,"seconds",round(pk[-1][0]-t0))
    for k,v in c.most_common(14): print("  ",k,v)
    print("  sec: radio_audio us_audio us_idle us_ping radio_ping radio_other")
    for s in range(0,20):
        r=per[s]; print(f"  {s:2d}: {r[('radio','audio')]:4d} {r[('us','audio')]:4d} {r[('us','idle')]:4d} {r[('us','ping')]:3d} {r[('radio','ping')]:3d} {sum(v for (w,k),v in r.items() if w=='radio' and k not in ('audio','ping'))}")
