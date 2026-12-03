/* Both predicates consume the single address from the original r_emit.
 * Config: target[20], mask_count, capture, reserved[2], lengths[64], masks[64][40].
 * Histogram counters are per batch. Records are bounded 28-byte public witnesses.
 */
#define VP_MAX_MASKS 64
#define VP_HIT_CAPACITY 256
kernel void vp_reset(global uint* stats) {
    uint j=(uint)get_global_id(0);if(j<67) stats[j]=0;
}
int vp_target(uchar address[20],global const uchar* config) {
    for(uint j=0;j<20;j++) {
        if(address[j]<config[j]) return 1;
        if(address[j]>config[j]) return 0;
    }
    return 1;
}
void vp_customer(uchar address[20],uint index,global const uchar* config,
                 global uint* stats,global uchar* records) {
    for(uint m=0;m<(uint)config[20];m++) {
        uint matched=1;
        for(uint j=0;j<(uint)config[24+m];j++) {
            uchar v=config[88+40*m+j];
            uchar a=j%2==0?address[j/2]>>4:address[j/2]&15;
            if(v!=255 && v!=a) {matched=0;break;}
        }
        if(!matched) continue;
        atomic_inc(stats+m);
        if(config[21]) {
            uint slot=atomic_inc(stats+64);
            if(slot<VP_HIT_CAPACITY) {
                uint off=slot*28;
                for(uint j=0;j<4;j++) {records[off+j]=(uchar)(index>>(8*j));records[off+4+j]=(uchar)(m>>(8*j));}
                for(uint j=0;j<20;j++) records[off+8+j]=address[j];
            } else atomic_inc(stats+65);
        }
    }
}
