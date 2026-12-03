/* SPDX-License-Identifier: MIT
 * Canonical field operations and Ethereum coordinate packing adapted from
 * Vanity Pro (see vendor/vanity-pro/LICENSE). All inputs are public.
 */
fe vp_add(fe a, fe b) {
    fe r;
    ulong carry = 0;
    for (uint i=0; i<8; i++) {
        ulong sum = (ulong)a.v[i] + b.v[i] + carry;
        r.v[i] = (uint)sum;
        carry = sum >> 32;
    }
    if (carry) {
        /* a+b < 2p, so folding the carry by 2^32+977 cannot overflow again. */
        carry = (ulong)r.v[0] + 977;
        r.v[0] = (uint)carry;
        carry = (carry >> 32) + (ulong)r.v[1] + 1;
        r.v[1] = (uint)carry;
        for (uint i=2; i<8; i++) {
            carry = (carry >> 32) + r.v[i];
            r.v[i] = (uint)carry;
        }
        return r;
    }
    fe p = modulus();
    return cmp(r,p) >= 0 ? subtract_raw(r,p) : r;
}
fe vp_sub(fe a, fe b) {
    fe r;
    ulong borrow = 0;
    for (uint i=0; i<8; i++) {
        ulong av = a.v[i], bv = (ulong)b.v[i] + borrow;
        r.v[i] = (uint)(av-bv);
        borrow = av < bv;
    }
    if (borrow) {
        ulong carry = 0;
        for (uint i=0; i<8; i++) {
            ulong sum = (ulong)r.v[i] + MODULUS[i] + carry;
            r.v[i] = (uint)sum;
            carry = sum >> 32;
        }
    }
    return r;
}
uint vp_swap32(uint v) {
    return (v>>24) | ((v>>8)&0xff00U) | ((v<<8)&0xff0000U) | (v<<24);
}
ulong vp_coordinate_word(uint high, uint low) {
    return vp_swap32(high) | ((ulong)vp_swap32(low)<<32);
}
/* The first word is in network target order. The other two retain Keccak's byte order. */
typedef struct { uint head; ulong middle, tail; } vp_address_words;
vp_address_words vp_address(fe x, fe y) {
    ethhash h = {{0}};
    for (uint i=0; i<4; i++) {
        h.q[i] = vp_coordinate_word(x.v[7-2*i], x.v[6-2*i]);
        h.q[4+i] = vp_coordinate_word(y.v[7-2*i], y.v[6-2*i]);
    }
    h.q[8] = 1; /* Ethereum domain. The permutation applies the final padding bit. */
    sha3_keccakf_ternary_address(&h);
    vp_address_words w = {vp_swap32((uint)(h.q[1]>>32)), h.q[2], h.q[3]};
    return w;
}
void vp_address_bytes(vp_address_words w, uchar out[20]) {
    for (uint i=0; i<4; i++) out[i] = (uchar)(w.head>>(24-8*i));
    for (uint i=0; i<8; i++) {
        out[4+i] = (uchar)(w.middle>>(8*i));
        out[12+i] = (uchar)(w.tail>>(8*i));
    }
}

/* Only the VanityPoW recurrence after this include uses these operations. */
#define mul vp_ptx_mul
#define sq vp_ptx_square
#define add vp_add
#define sub vp_sub
