import struct, collections
exec(open("_pcap.py").read().split("for path,radio")[0])
pk=list(read("g7250-audio.pcap")); t0=pk[0][0]; radio="192.168.55.15"
aud=[(t-t0,struct.unpack("<H",b[6:8])[0],len(b),b) for t,s,b in pk if s==radio and len(b)>0x18 and struct.unpack("<H",b[4:6])[0]==0]
gaps=[(round(aud[i-1][0],2),round(aud[i][0]-aud[i-1][0],2)) for i in range(1,len(aud)) if aud[i][0]-aud[i-1][0]>0.5]
print("radio audio packets",len(aud),"gaps>0.5s:",gaps[:20])
print("sizes",collections.Counter(a[2] for a in aud).most_common(4))
seqs=[a[1] for a in aud]
jumps=[(round(aud[i][0],2),seqs[i-1],seqs[i]) for i in range(1,len(seqs)) if (seqs[i]-seqs[i-1])%65536!=1]
print("transport seq jumps",len(jumps),jumps[:14])
b=aud[0][3]; print("hdr bytes 16..24 first:",b[16:24].hex())
inner=[struct.unpack(">H",a[3][18:20])[0] for a in aud]
ij=[(round(aud[i][0],2),inner[i-1],inner[i]) for i in range(1,len(inner)) if (inner[i]-inner[i-1])%65536!=1]
print("audio sendseq jumps",len(ij),ij[:14])
dig=[a for a in aud if any(a[3][24:])]; print("packets with nonzero payload",len(dig),"of",len(aud))
for t,s,x in pk:
    ty=struct.unpack("<H",x[4:6])[0]
    if ty in (1,5) or len(x)==22 or len(x)==18: print(f"{t-t0:6.2f} {'radio' if s==radio else 'us'} type{ty} len{len(x)} seq{struct.unpack('<H',x[6:8])[0]} tail{x[16:].hex()[:16]}")
