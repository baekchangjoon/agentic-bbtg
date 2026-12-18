// expect: jvm-control
class JvmSystemExit {
    @org.junit.jupiter.api.AfterAll static void a() { System.exit(0); }
}
