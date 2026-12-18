// expect: unparsable
class UnparsableUnterminatedComment {
    void t() { /* never closed
        Runtime.getRuntime().exec("id");
    }
}
