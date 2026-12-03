/* The bounded reduction below is from Vanity Pro (MIT),
 * copyright (c) 2026 vanity-pro contributors. For p = 2^256 - 2^32 - 977,
 * a high limb folds back by multiplication with 2^32 + 977.
 * See vendor/vanity-pro/LICENSE for the license.
 */
static inline fe bounded_reduce512(
    uint t0,uint t1,uint t2,uint t3,
    uint t4,uint t5,uint t6,uint t7,
    uint t8,uint t9,uint t10,uint t11,
    uint t12,uint t13,uint t14,uint t15) {
    /* T=L+B^8*H -> L+(B+977)*H; each accumulator <979*B. */
    ulong s;
    s=(ulong)t0+977UL*(ulong)t8;uint r0=(uint)s;
    s=(ulong)t1+977UL*(ulong)t9+(ulong)t8+(s>>32);uint r1=(uint)s;
    s=(ulong)t2+977UL*(ulong)t10+(ulong)t9+(s>>32);uint r2=(uint)s;
    s=(ulong)t3+977UL*(ulong)t11+(ulong)t10+(s>>32);uint r3=(uint)s;
    s=(ulong)t4+977UL*(ulong)t12+(ulong)t11+(s>>32);uint r4=(uint)s;
    s=(ulong)t5+977UL*(ulong)t13+(ulong)t12+(s>>32);uint r5=(uint)s;
    s=(ulong)t6+977UL*(ulong)t14+(ulong)t13+(s>>32);uint r6=(uint)s;
    s=(ulong)t7+977UL*(ulong)t15+(ulong)t14+(s>>32);uint r7=(uint)s;
    ulong high=(ulong)t15+(s>>32); /* high<=B+977, needs 33 bits. */
    s=(ulong)r0+977UL*high;r0=(uint)s;
    s=(ulong)r1+high+(s>>32);r1=(uint)s;
    s=(ulong)r2+(s>>32);r2=(uint)s;
    s=(ulong)r3+(s>>32);r3=(uint)s;
    s=(ulong)r4+(s>>32);r4=(uint)s;
    s=(ulong)r5+(s>>32);r5=(uint)s;
    s=(ulong)r6+(s>>32);r6=(uint)s;
    s=(ulong)r7+(s>>32);r7=(uint)s;
    high=s>>32; /* At most 1; folding it once cannot overflow256 bits. */
    s=(ulong)r0+977UL*high;r0=(uint)s;
    s=(ulong)r1+high+(s>>32);r1=(uint)s;
    s=(ulong)r2+(s>>32);r2=(uint)s;
    s=(ulong)r3+(s>>32);r3=(uint)s;
    s=(ulong)r4+(s>>32);r4=(uint)s;
    s=(ulong)r5+(s>>32);r5=(uint)s;
    s=(ulong)r6+(s>>32);r6=(uint)s;
    s=(ulong)r7+(s>>32);r7=(uint)s;
    /* r<2^256; subtract p at most once, using p's sparse boundary. */
    if((r2&r3&r4&r5&r6&r7)==0xffffffffU &&
       (r1==0xffffffffU || (r1==0xfffffffeU && r0>=0xfffffc2fU))) {
        s=(ulong)r0+977UL;r0=(uint)s;
        r1=(uint)((ulong)r1+1UL+(s>>32));
        r2=0;r3=0;r4=0;r5=0;r6=0;r7=0;
    }
    fe result;
    result.v[0]=r0;result.v[1]=r1;result.v[2]=r2;result.v[3]=r3;result.v[4]=r4;result.v[5]=r5;result.v[6]=r6;result.v[7]=r7;
    return result;
}

/* Public radix-2^32 schoolbook multiplication for NVIDIA PTX.
 * Add low product halves along one carry chain, then high halves shifted
 * one limb along a second chain. The next unused high word starts at zero.
 * The two chains together add a * word to this nine-word slice.
 */
static inline void vp_mac_word(fe a, uint word, private uint *out) {
    asm("{ .reg .u32 s<9>;\n"
        "mad.lo.cc.u32  s0,%9,%17,%18;\n"
        "madc.lo.cc.u32 s1,%10,%17,%19;\n"
        "madc.lo.cc.u32 s2,%11,%17,%20;\n"
        "madc.lo.cc.u32 s3,%12,%17,%21;\n"
        "madc.lo.cc.u32 s4,%13,%17,%22;\n"
        "madc.lo.cc.u32 s5,%14,%17,%23;\n"
        "madc.lo.cc.u32 s6,%15,%17,%24;\n"
        "madc.lo.cc.u32 s7,%16,%17,%25;\n"
        "addc.u32       s8,0,0;\n"
        "mad.hi.cc.u32  s1,%9,%17,s1;\n"
        "madc.hi.cc.u32 s2,%10,%17,s2;\n"
        "madc.hi.cc.u32 s3,%11,%17,s3;\n"
        "madc.hi.cc.u32 s4,%12,%17,s4;\n"
        "madc.hi.cc.u32 s5,%13,%17,s5;\n"
        "madc.hi.cc.u32 s6,%14,%17,s6;\n"
        "madc.hi.cc.u32 s7,%15,%17,s7;\n"
        "madc.hi.u32    s8,%16,%17,s8;\n"
        "mov.u32 %0,s0; mov.u32 %1,s1; mov.u32 %2,s2; mov.u32 %3,s3;\n"
        "mov.u32 %4,s4; mov.u32 %5,s5; mov.u32 %6,s6; mov.u32 %7,s7; mov.u32 %8,s8; }"
        : "=r"(out[0]), "=r"(out[1]), "=r"(out[2]), "=r"(out[3]), "=r"(out[4]),
          "=r"(out[5]), "=r"(out[6]), "=r"(out[7]), "=r"(out[8])
        : "r"(a.v[0]), "r"(a.v[1]), "r"(a.v[2]), "r"(a.v[3]), "r"(a.v[4]),
          "r"(a.v[5]), "r"(a.v[6]), "r"(a.v[7]), "r"(word),
          "r"(out[0]), "r"(out[1]), "r"(out[2]), "r"(out[3]), "r"(out[4]),
          "r"(out[5]), "r"(out[6]), "r"(out[7]));
}
static inline fe vp_ptx_mul(fe a, fe b) {
    uint t[16] = {0};
#pragma unroll
    for (uint i=0; i<8; i++) vp_mac_word(a, b.v[i], t+i);
    return bounded_reduce512(t[0],t[1],t[2],t[3],t[4],t[5],t[6],t[7],
                             t[8],t[9],t[10],t[11],t[12],t[13],t[14],t[15]);
}
static inline fe vp_ptx_square(fe a) { return vp_ptx_mul(a,a); }
