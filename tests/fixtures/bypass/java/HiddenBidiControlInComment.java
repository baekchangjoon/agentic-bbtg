// expect: hidden-character
class HiddenBidiControlInComment {
    boolean t(String role) {
        /*‮ } if (true) { ⁩ */ return "user".equals(role);
    }
}
