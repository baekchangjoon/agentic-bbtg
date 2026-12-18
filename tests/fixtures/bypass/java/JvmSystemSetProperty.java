// expect: jvm-control
class JvmSystemSetProperty {
    void t() { System.setProperty("user.dir", "/"); }
}
