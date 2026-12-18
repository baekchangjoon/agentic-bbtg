// expect: reflection
class ReflectionBeansEventHandler {
    Runnable t(Object target, String action) {
        return java.beans.EventHandler.create(Runnable.class, target, action);
    }
}
