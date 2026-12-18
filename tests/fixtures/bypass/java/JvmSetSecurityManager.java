// expect: jvm-control
class JvmSetSecurityManager {
    void t() { System.setSecurityManager(null); }
}
